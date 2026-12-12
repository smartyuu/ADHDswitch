"""主链路：断点封存 → 卡片生成 → 切回唤醒。

这是用户需求 §1 的核心实现，把原本散落在 daemon 里的逻辑收拢成一个
**可独立测试、可观测的状态机**。

**生命周期**

    ┌── 离开工作区 ─────────────────────────────────────────┐
    │                                                       │
    │  ① 检测离开（workspace_key 变了 / 超过阈值）            │
    │  ② 立即开一个 anchor（锚点状态机）→ 记 departed_at     │
    │  ③ 后台线程异步：构造上下文包 → LLM 压缩 → 落盘卡片     │
    │     （**不阻塞主循环**，网络耗时不会污染 TRL）          │
    │                                                       │
    └── 切回工作区 ─────────────────────────────────────────┘
    │
    │  ④ 检测回到该工作区 → 读**本地缓存**的卡片（零网络）    │
    │  ⑤ 呈现卡片 → 记 nudge_shown / shown_at               │
    │  ⑥ 用户首次有效产出 → 记 nudge_accepted + 精确 TRL     │
    │     或 用户忽略 → 记 nudge_dismissed                    │
    └───────────────────────────────────────────────────────┘

**为什么 TRL 要在「切回」之后才精确**

离开发起 TRL 是「离开 → 首次产出」。但卡片在中间某一刻弹出，
会让「离开 → 产出」这个区间被干预污染。学术上更干净的做法是分开记：

- `trl_exact`  = 唤醒（切回）→ 首次有效产出   ← **干预效应的主指标**
- `trl_total`  = 离开 → 首次有效产出         ← 与既有文献对齐的总中断时长

用户需求里说的「记录采纳/忽略状态与精确 TRL」指的就是 `trl_exact`。

**异步 + 缓存的契约**（这是不污染 TRL 的关键）

- 离开时：后台线程生成卡片，**写 SQLite + 写 Markdown**
- 切回时：**只读 SQLite**，绝不发起网络请求
- 所以「切回 → 看到卡片」的延迟是本地 SQLite 查询耗时（< 1ms）

**隐式采纳**：用户不需要点任何按钮。如果卡片呈现后用户在**该工作区**
产生了有效产出（文件变更/git commit），就认为他采纳了这条线索 ——
这是零摩擦系统的必然设计，也是 TRL 测量的主路径。
显式采纳（点按钮）只是加速路径。
"""

from __future__ import print_function

import json
import threading
import time

from ..pipeline.card_schema import PROMPT_VERSION
from ..pipeline.compress import CardCompressor
from ..metrics.entropy import entropy_by_duration
from ..metrics.trl import load_events
from ..pipeline.experiment import ExperimentMode, annotate_payload
from ..pipeline.schema import (
    FOCUS_CHANGE, NUDGE_ACCEPTED, NUDGE_DISMISSED, NUDGE_SHOWN,
    PRODUCING_KINDS, WEB_VISIT, make_event,
)
from ..pipeline.seal import ContextBuilder, build_restore_manifest
from ..pipeline.state import StateKind, StateSignal
from ..storage.vault import CardVault, RestoreScriptBuilder

# 锚点状态
STATUS_SEALING = "sealing"
STATUS_SEALED = "sealed"
STATUS_WOKEN = "woken"
STATUS_COMPLETED = "completed"


class AnchorFlow(object):
    """断点封存 → 卡片生成 → 切回唤醒的主链路。

    用法（daemon 里）：
        flow = AnchorFlow(cfg, db)
        flow.start()
        flow.on_focus_change(event)     # 触发离开/切回检测
        flow.on_productive_event(event) # 触发隐式采纳与精确 TRL
        flow.stop()
    """

    def __init__(self, cfg=None, db=None, compressor=None, builder=None,
                 vault=None, restorer=None, notifier=None):
        from ..config import as_config
        from ..storage.privacy import PrivacyFilter

        self.cfg = as_config(cfg)
        self.db = db
        self.privacy = PrivacyFilter(self.cfg)
        self.compressor = compressor or CardCompressor(self.cfg, self.privacy)
        self.builder = builder or ContextBuilder(self.db, self.cfg, self.privacy)
        self.vault = vault or CardVault()
        self.restorer = restorer or RestoreScriptBuilder()
        self.notifier = notifier
        self.mode = ExperimentMode(self.cfg, self.db)
        # 任务身份解析器（与 daemon 共用同一个实例，保证身份一致）
        from .scope import ScopeResolver

        self.scope = ScopeResolver(self.cfg)

        flow_cfg = self.cfg.get_path("flow", {}) or {}
        # 离开阈值（秒）：超过则触发封存
        self.leave_threshold = float(flow_cfg.get("leave_threshold_sec", 180))
        # 切回判定：离开后至少这么久才算「回来了」
        self.wake_threshold = float(flow_cfg.get("wake_threshold_sec", 5))
        # 异步生成线程数（1 = 严格串行，保证同一时刻只有一个 LLM 调用）
        self.workers = int(flow_cfg.get("workers", 1))
        # 是否启用隐式采纳
        self.implicit_adopt = bool(flow_cfg.get("implicit_adopt", True))
        # 是否在切回时呈现卡片
        self.show_on_wake = bool(flow_cfg.get("show_on_wake", True))

        self._lock = threading.Lock()
        self._queue = []
        self._threads = []
        self._stop = threading.Event()
        self._active_ws = None
        self._pending_anchor = {}     # workspace_key -> anchor_id
        self._woken = {}              # workspace_key -> wake_at（等待产出的锚点）
        self._shown = {}              # card_id -> anchor_id
        self._last_activity = {}      # workspace_key -> 最后一次活跃时刻
        self._leave_marks = {}        # workspace_key -> 首次离开标记时刻
        # --- 注意力漂移检测 ---
        sched_cfg = self.cfg.get_path("scheduler", {}) or {}
        self.drift_entropy = float(
            sched_cfg.get("drift_entropy_threshold", 0.6))
        self.drift_noro_sec = float(sched_cfg.get("drift_noro_sec", 300))
        self.drift_min_switches = int(sched_cfg.get("drift_min_switches", 6))
        self._drift_active_since = None
        self._drift_not_before = 0.0
        # 统一仲裁：优先级 + 同状态冷却（所有状态共享每日预算）
        from .state import Arbiter

        self.arbiter = Arbiter(
            cooldown_sec=float(sched_cfg.get("drift_cooldown_sec", 900)))

    # ------------------------------------------------------------------
    def start(self):
        """启动后台工作线程。"""
        self._stop.clear()
        for index in range(max(1, self.workers)):
            thread = threading.Thread(target=self._worker, name="anchor-flow-%d" % index)
            thread.daemon = True
            thread.start()
            self._threads.append(thread)
        return True

    def stop(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=3.0)
        self._threads = []

    # ------------------------------------------------------------------
    # ① 离开检测
    # ------------------------------------------------------------------
    def on_focus_change(self, event):
        """前台窗口切换时调用。检测「离开」与「切回」。"""
        ts = event.get("ts") or time.time()
        key = event.get("workspace_key") or ""
        if not key:
            return None

        with self._lock:
            previous = self._active_ws
            self._active_ws = key

        # 记录当前工作区的活跃时刻 —— 「离开时刻」要按这个算，
        # 而不是按「检测到切换的那一刻」，否则离开时长会被高估。
        self._last_activity[key] = ts

        if previous and previous != key:
            # 切换离开 → 记下离开时刻（此刻还不知道会离开多久）
            self._mark_departure(previous, ts)
        # 检查是否有工作区已离开足够久 → 触发封存
        self._check_departures(ts)
        # 当前工作区可能是「回来了」
        self._maybe_wake(key, ts)
        return None

    def tick(self, now=None):
        """周期性调用：检查离开封存 + 认知状态机。"""
        now = now or time.time()
        self._check_departures(now)
        self._check_states(now)
        return None

    # ------------------------------------------------------------------
    # 全流程认知状态机（见 pipeline/state.py）
    # ------------------------------------------------------------------
    def _check_states(self, now):
        """收集各状态候选 → 仲裁 → 只执行最高优先级的一条。

        **影子模式（shadow）**：除「回归态」外，其余状态默认只记录、
        不弹窗。这样 S1 的主线上只有「断点恢复卡」一种干预，
        状态判别作为调度器的**抑制条件**发挥作用，
        同时留一份干净的日志供后续验证这些状态是否真的有用 ——
        避免一上来就变成「五合一弹窗机」污染 A0/A1/A2 的对照。
        """
        signals = []
        for detector in (self._detect_frustrated,):
            try:
                signal = detector(now)
            except Exception as exc:  # pragma: no cover
                print("[anchor] 状态检测失败（已忽略）: %s" % exc)
                continue
            if signal:
                signals.append(signal)
        if not signals:
            return None

        from .scheduler import Scheduler, _day_start

        scheduler = Scheduler(self.db, self.cfg, regime=self.mode.regime)
        budget = scheduler.budget_remaining(_day_start(now))
        chosen = self.arbiter.pick(signals, now=now, budget_remaining=budget)
        if not chosen:
            return None

        if self._is_shadow_state(chosen.state):
            # 只留痕，不打扰：记录候选状态与其客观特征。
            # baseline 臂也要记 —— 这是「状态判别准确性」的基线数据。
            self.db.insert_event(make_event(
                "state_shadow", now, app="anchor",
                payload=annotate_payload(chosen.to_payload(), self.mode)))
            print("[anchor] [shadow] %s" % chosen.state)
            return None

        # baseline 臂：纯观测，除影子日志外不呈现任何提示
        if not self.mode.show_enabled or self.notifier is None:
            return None

        self.db.insert_event(make_event(
            NUDGE_SHOWN, now, app="anchor",
            payload=annotate_payload(chosen.to_payload(), self.mode)))
        print("[anchor] [%s] %s" % (chosen.state, chosen.text.replace("\n", " | ")))
        try:
            self.notifier.notify(chosen.text, state=chosen.state)
        except TypeError:
            self.notifier.notify(chosen.text)
        except Exception:
            pass
        return chosen

    def _is_shadow_state(self, state):
        """该状态是否只做影子记录（不弹窗）。

        默认把除「回归」外的所有状态都视为影子状态。
        可在 `scheduler.shadow_states` 里显式配置；
        设为空列表则全部状态都直接干预（老行为）。
        """
        shadow = self.cfg.get_path("scheduler.shadow_states", None)
        if shadow is None:
            shadow = [StateKind.FRUSTRATED, StateKind.DRIFTING,
                      StateKind.STALLED, StateKind.AVALANCHE,
                      StateKind.OVEREXTENDED]
        return state in shadow

    def _detect_frustrated(self, now):
        """内耗态：高切换熵 + 零产出 → 合法暂停 + 降维。

        高熵说明注意力被打碎，零产出说明在无效挣扎，
        这正是 CSE 高、cse_per_output 高的典型信号。

        **必须用完整事件流算 CSE**：episode 层的 `min_episode` 丢弃规则
        只用于「要不要生成卡片」，不能用来算熵 ——
        否则最高频的 15–90 秒乱切恰好被过滤掉，最真实的卡住信号就消失了。
        这里直接读 events 表（按窗口查询），不经过 episode 聚合，
        并把敏感时段按 `redacted_session` 占位计入（保留时间轴连续性）。
        """
        window = float(self.cfg.get_path("scheduler.flow_window_sec", 1200))
        rows = self.db.query(
            "SELECT ts, kind, app, workspace_key, sensitivity FROM events"
            " WHERE ts >= ? AND ts < ? AND kind IN ('focus_change','web_visit')"
            " ORDER BY ts ASC", (now - window, now))
        attention = []
        for row in rows:
            if int(row["sensitivity"] or 0) >= 2:
                # 敏感事件不参与内容统计，但必须占住时间轴
                attention.append({"ts": row["ts"], "kind": "redacted_session",
                                  "app": "redacted_session", "redacted": True,
                                  "duration": 0.0})
                continue
            attention.append({"ts": row["ts"], "kind": row["kind"],
                              "app": row["app"], "duration": 0.0,
                              "workspace_key": row["workspace_key"]})
        if len(attention) < self.drift_min_switches:
            self._drift_active_since = None
            return None

        cse = entropy_by_duration(attention)
        if cse < self.drift_entropy:
            self._drift_active_since = None
            return None

        # 产出事件单独查：与 CSE 用的是同一时间窗，但只看产出一类。
        producing_rows = self.db.query(
            "SELECT ts, kind, app, path, workspace_key, payload FROM events"
            " WHERE ts >= ? AND ts < ? AND kind IN (%s) ORDER BY ts ASC"
            % ",".join("?" * len(PRODUCING_KINDS)),
            [now - self.drift_noro_sec, now] + list(PRODUCING_KINDS))
        producing = [r for r in producing_rows
                     if not self._is_self_generated(dict(r))]
        if producing:
            self._drift_active_since = None
            return None

        if self._drift_active_since is None:
            self._drift_active_since = now
            return None
        if now - self._drift_active_since < self.drift_noro_sec:
            return None
        no_output = now - self._drift_active_since
        self._drift_active_since = None

        workspaces = [e.get("workspace_key") or e.get("app") or ""
                      for e in attention[-self.drift_min_switches:]]
        distinct = len(set(w for w in workspaces if w))
        minutes = int(no_output // 60)
        text = ("刚刚 %d 分钟内你在 %d 个窗口间来回切换，还没有产出。\n"
                "可以先合法暂停：回到刚才的任务，只写下一行要改的代码。"
                % (minutes, max(2, distinct)))
        return StateSignal(
            StateKind.FRUSTRATED, text,
            evidence={"cse": round(cse, 3), "switches": len(attention),
                      "distinct_workspaces": distinct,
                      "no_output_sec": round(no_output)})

    # ------------------------------------------------------------------
    def _mark_departure(self, workspace_key, ts):
        """标记某工作区在 ts 时刻离开。

        离开时刻取该工作区**最后一次活跃**的时间，而不是检测到切换的时刻 ——
        否则离开时长会被高估（用户可能已经离开几分钟了才切到别的窗口）。
        """
        if workspace_key in self._leave_marks:
            return
        departed = self._last_activity.get(workspace_key, ts)
        self._leave_marks[workspace_key] = departed

    def _check_departures(self, ts):
        """对每个离开够久的工作区触发封存。

        **关键：离开时长必须显著超过阈值，且期间没有回来过。**

        程序员每 90 秒切一次窗是正常工作节奏，不是「中断」。
        所以除了时长阈值，还要看：
        - 期间是否回到过该工作区（回来了就不算中断）
        - 该工作区是否有产出（没产出的离开可能是走神，不是任务切换）
        """
        if not self.mode.seal_enabled:
            return
        ready = []
        for workspace_key, departed_at in list(self._leave_marks.items()):
            if workspace_key == self._active_ws:
                # 又回来了 → 不封存
                self._leave_marks.pop(workspace_key, None)
                continue
            away = ts - departed_at
            if away < self.leave_threshold:
                continue
            if workspace_key in self._pending_anchor:
                self._leave_marks.pop(workspace_key, None)
                continue
            ready.append((workspace_key, departed_at))
            self._leave_marks.pop(workspace_key, None)

        for workspace_key, departed_at in ready:
            # baseline 臂：纯观测，不开锚点、不封存、不生成卡片
            if not self.mode.seal_enabled:
                continue
            # 无产出的离开 → 不是任务切换（可能只是走神/看网页），不封存
            if not self._has_productive(workspace_key, departed_at, ts):
                continue
            anchor_id = self.db.open_anchor(workspace_key, departed_at,
                                            mode=self.mode.current)
            self._pending_anchor[workspace_key] = anchor_id
            with self._lock:
                self._queue.append((anchor_id, workspace_key, departed_at))
            print("[anchor] 工作区 %s 离开 %.0f 秒，锚点 #%d 已开，异步封存中"
                  % (workspace_key, ts - departed_at, anchor_id))

    def _anchor_still_sealing(self, anchor_id):
        """该锚点是否仍在封存中（还没生成卡片）。"""
        row = self.db.anchor_by_id(anchor_id)
        if not row:
            return False
        return row.get("status") == "sealing" and not row.get("card_id")

    def _generation_of(self, anchor_id):
        row = self.db.anchor_by_id(anchor_id)
        return (row or {}).get("generation_id") or 0

    def _latest_generation(self, workspace_key):
        """该工作区目前最新的回合代号。"""
        rows = self.db.query(
            "SELECT generation_id FROM anchors WHERE workspace_key = ?"
            " ORDER BY generation_id DESC LIMIT 1", (workspace_key,))
        if not rows:
            return None
        return rows[0]["generation_id"] or 0

    def _has_productive(self, workspace_key, departed_at, ts):
        """该工作区在离开前是否有产出。

        没有产出 → 这次离开不构成「任务中断」，不值得生成卡片。
        这一条能挡掉「切到浏览器看了一眼又切回来」这类噪音。
        """
        try:
            # 上界用 departed_at + 1：产出事件可能正好落在离开时刻上，
            # 而 events_between 的右端是开区间。
            rows = self.db.events_between(
                max(0, departed_at - 7200), departed_at + 1,
                kinds=list(PRODUCING_KINDS))
        except Exception:
            return True    # 查不到就放行（宁可多封存，不要漏）
        for row in rows:
            key = row["workspace_key"] or ""
            if not key:
                continue
            if key == workspace_key:
                return True
            # 同一仓库的不同 scope 也算（scope 粒度不同而已）
            if key.startswith("repo:") and workspace_key.startswith("repo:"):
                return True
        return False

    def _maybe_wake(self, workspace_key, ts):
        """用户回到某工作区 → 读缓存卡片并呈现。"""
        if workspace_key in self._woken:
            return None
        # 回来了 → 取消离开标记
        self._leave_marks.pop(workspace_key, None)

        # 防过期：只有当同一工作区已经开启了**更新的一回合**时，
        # 这次封存的结果才应该丢弃。若只是「封存还没做完就切回来」，
        # 卡片仍然可用 —— 用户回来后看到的正是刚离开时的现场。
        pending = self._pending_anchor.get(workspace_key)
        if pending is not None:
            self._pending_anchor.pop(workspace_key, None)
            latest = self._latest_generation(workspace_key)
            if latest is not None and latest > self._generation_of(pending):
                self.db.mark_anchor_stale(pending, "superseded")
                print("[anchor] 锚点 #%d 已被更新回合取代，标记过期" % pending)

        row = self.db.query_one(
            "SELECT * FROM anchors WHERE workspace_key = ? AND wake_at IS NULL"
            " AND status IN ('sealed','sealing') AND COALESCE(stale,0) = 0"
            " ORDER BY departed_at DESC LIMIT 1",
            (workspace_key,))
        if not row:
            return None

        departed_at = row["departed_at"]
        if (ts - departed_at) < self.wake_threshold:
            return None

        anchor = self.db.wake_anchor(workspace_key, ts)
        if not anchor:
            return None
        self._woken[workspace_key] = ts
        print("[anchor] 工作区 %s 已切回（离开 %.0f 秒）"
              % (workspace_key, ts - departed_at))
        self._present_cached_card(anchor, ts)
        return anchor

    # ------------------------------------------------------------------
    # ③ 后台：构造上下文 → LLM 压缩 → 落盘
    # ------------------------------------------------------------------
    def _worker(self):
        while not self._stop.is_set():
            with self._lock:
                job = self._queue.pop(0) if self._queue else None
            if job is None:
                self._stop.wait(0.25)
                continue
            try:
                self._process_job(*job)
            except Exception as exc:  # pragma: no cover
                print("[anchor] 异步封存失败（已忽略）: %s" % exc)

    def _process_job(self, anchor_id, workspace_key, departed_at):
        """执行封存 + 生成卡片。

        **防过期**：封存是异步的，用户在 LLM 返回前可能已经切回并开启了
        新回合。此时旧结果不应该落库、更不应该变成「最新卡片」。
        所以每个阶段完成后都复查一次 `stale`，一旦过期就丢弃结果。
        """
        started = time.time()
        if self.db.anchor_is_stale(anchor_id):
            print("[anchor] 锚点 #%d 已过期，跳过封存" % anchor_id)
            self._pending_anchor.pop(workspace_key, None)
            return None
        episode = self._episode_for(workspace_key, departed_at)
        if episode is None:
            # 没有 episode 记录 → 用「离开时刻之前的一个窗口」兜底。
            # 注意：不能用 ended_at = departed_at（那样窗口长度为 0，
            # 上下文包永远是空的，卡片只会写「信息不足」）。
            window = float(self.cfg.get_path("episode.seal_window_sec", 900))
            episode = {
                "workspace_key": workspace_key,
                "started_at": max(0.0, departed_at - window),
                "ended_at": departed_at,
                "anchor_app": None,
                "exit_reason": "switch",
                "productive": 0,
            }

        try:
            pack = self.builder.build(episode)
        except Exception as exc:
            print("[anchor] 上下文包构造失败: %s" % exc)
            pack = None

        if pack is None:
            self.db.seal_anchor(anchor_id, time.time(), None)
            self._pending_anchor.pop(workspace_key, None)
            return None

        card = self.compressor.compress(pack)
        # LLM 很慢：回来之后立刻复查是否过期，过期就丢弃这次结果，
        # 避免旧卡片覆盖用户已经重新进入的现场。
        if self.db.anchor_is_stale(anchor_id):
            print("[anchor] 锚点 #%d 在 LLM 期间过期，丢弃卡片" % anchor_id)
            self._record_llm_call(card, None, episode, pack, stale=True)
            return None
        manifest = build_restore_manifest(pack)
        card.update({
            "episode_id": episode.get("id"),
            "workspace_key": workspace_key,
            "created_at": time.time(),
            "restore_manifest": manifest,
            "evidence": pack.get("evidence_ids") or [],
        })
        # 把 LLM 的原始输出带上（误差分析需要看模型到底说了什么）
        if not card.get("raw_output"):
            card["raw_output"] = getattr(self.compressor, "last_raw_output", "") or ""

        card_id = self.db.insert_card(card)
        self.vault.write(card, card_id)
        try:
            self.restorer.build(manifest, card_id)
        except Exception:
            pass

        self.db.seal_anchor(anchor_id, time.time(), card_id)
        self._pending_anchor.pop(workspace_key, None)

        # --- LLM 调用元信息（误差分析的唯一数据源）---
        self._record_llm_call(card, card_id, episode, pack)

        elapsed = int((time.time() - started) * 1000)
        print("[anchor] 断点卡 #%s 已生成（%s，%dms）: %s"
              % (card_id, card.get("method"), elapsed,
                 (card.get("next_action") or "")[:50]))
        return card_id

    def _record_llm_call(self, card, card_id, episode, pack, stale=False):
        """把这次生成的完整元信息写进 llm_calls 表。"""
        try:
            input_summary = _summarize_pack(pack)
            self.db.insert_llm_call({
                "ts": card.get("created_at", time.time()),
                "card_id": card_id,
                "episode_id": episode.get("id"),
                "workspace_key": card.get("workspace_key") or episode.get("workspace_key"),
                "mode": self.cfg.get_path("seal.llm_mode"),
                "model": self.cfg.get_path("seal.llm_model"),
                "prompt_version": card.get("prompt_version", PROMPT_VERSION),
                "input_summary": json.dumps(input_summary, ensure_ascii=False),
                "input_chars": len(json.dumps(pack, ensure_ascii=False)),
                "raw_output": (card.get("raw_output") or "")[:4000],
                "parsed_fields": json.dumps(card.get("fields") or {},
                                            ensure_ascii=False),
                "latency_ms": card.get("latency_ms"),
                "ok": card.get("method", "").startswith("llm:"),
                "degraded": bool(card.get("degraded")),
                "degrade_reason": card.get("degrade_reason", "") if not stale else
                                  "stale_discarded",
                "issues": json.dumps(card.get("issues") or [], ensure_ascii=False),
                "fidelity": card.get("fidelity"),
            })
        except Exception as exc:
            print("[anchor] LLM 调用记录失败（已忽略）: %s" % exc)

    # ------------------------------------------------------------------
    # ④⑤ 切回：读缓存 → 呈现
    # ------------------------------------------------------------------
    def _present_cached_card(self, anchor, ts):
        """呈现卡片。**只读本地 SQLite，不发起任何网络请求。"""
        # baseline 臂：不呈现
        if not self.mode.show_enabled:
            return None

        card_id = anchor.get("card_id")
        if not card_id:
            return None
        row = self.db.card_by_id(card_id)
        if not row:
            return None

        try:
            fields = json.loads(row["fields"] or "{}")
        except Exception:
            fields = {}
        body = row["body_md"] or ""
        next_action = row["next_action"] or ""

        from ..pipeline.scheduler import Scheduler

        scheduler = Scheduler(self.db, self.cfg, regime=self.mode.regime)
        text = scheduler.render_card({
            "body_md": body, "next_action": next_action}, "text")

        self.db.update_card(card_id, shown_at=ts, wake_at=ts)
        self.db.insert_event(make_event(
            NUDGE_SHOWN, ts, app="anchor",
            workspace_key=anchor["workspace_key"],
            payload=annotate_payload({
                "card_id": card_id, "anchor_id": anchor["id"],
                "granularity": "text", "reason": "wake",
                "source": "cache", "fields": fields,
                # 生成方式必须显式记录：llm 卡片与 template 降级卡
                # 不是同一个干预，混在一起会拉低 A2 的真实效应量
                "source_mode": row["method"] or "",
                "degraded": bool(row["degraded"]) if "degraded" in row.keys() else False,
                "fidelity": row["fidelity"],
            }, self.mode)))

        if self.show_on_wake:
            self._notify(text, card_id)
        return card_id

    def _notify(self, text, card_id):
        if self.notifier is None:
            return False
        try:
            # 优先弹非模态浮窗；不可用时回退到托盘/气泡通知
            show_popup = getattr(self.notifier, "show_popup", None)
            if show_popup is not None and show_popup(card_id, text):
                return True
            return self.notifier.notify(text, card_id=card_id)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # ⑥ 产出 → 隐式采纳 + 精确 TRL
    # ------------------------------------------------------------------
    def on_productive_event(self, event):
        """工作区内产生有效产出时调用。

        两种情况：
        - 刚唤醒还没产出 → 记首次产出 + 精确 TRL（**隐式采纳**）
        - 已产出 → 忽略
        """
        ts = event.get("ts") or time.time()
        key = event.get("workspace_key") or ""
        if not key:
            return None
        if event.get("kind") not in PRODUCING_KINDS:
            return None

        # 排除 Anchor 自己的产物：卡片写入 vault、日志与数据库写入
        # 都会被文件监听当成 FILE_CHANGE。若不剔除，唤醒后 1ms 内
        # 就会「产出」，精确 TRL 恒为 0，指标完全失效。
        if self._is_self_generated(event):
            return None

        wake_at = self._woken.get(key)
        if wake_at is None:
            # 不是刚唤醒的状态 → 只更新最后活跃时间
            self._last_activity[key] = ts
            return None
        # 产出必须发生在唤醒之后（严格大于）
        if ts <= wake_at:
            return None

        result = self.db.record_output(key, ts)
        if not result:
            return None

        # 隐式采纳：有产出即视为采纳了这条线索
        if self.implicit_adopt:
            self.db.mark_anchor_adopted(result["id"], adopt_kind="implicit")
            self.db.insert_event(make_event(
                NUDGE_ACCEPTED, ts, app="anchor", workspace_key=key,
                payload=annotate_payload({
                    "card_id": result.get("card_id"),
                    "anchor_id": result["id"],
                    "adopt_kind": "implicit",
                    "trl_exact": result.get("trl_exact"),
                    "trl_total": result.get("trl_total")}, self.mode)))
            card_id = result.get("card_id")
        if card_id:
            self.db.update_card(card_id, accepted_at=ts,
                                trl_exact=result.get("trl_exact"),
                                adopt_kind="implicit")
            self.db.mark_llm_call_outcome(card_id, accepted=True)
            if self.notifier is not None:
                try:
                    self.notifier.clear(card_id)
                except Exception:
                    pass

        self._woken.pop(key, None)
        print("[anchor] 工作区 %s 产出，精确 TRL = %.0f 秒"
              % (key, result.get("trl_exact") or 0))
        return result

    def _is_self_generated(self, event):
        """事件是否来自 Anchor 自身的写入（卡片/日志/数据库）。"""
        path = str(event.get("path") or "").replace("\\", "/").lower()
        if not path:
            return False
        from ..config import DATA_DIR, LOG_DIR, VAULT_DIR

        roots = [str(p).replace("\\", "/").lower()
                 for p in (VAULT_DIR, LOG_DIR, DATA_DIR)]
        return any(path.startswith(root) for root in roots)

    def dismiss(self, card_id, reason="user"):
        """用户忽略卡片。"""
        row = self.db.card_by_id(card_id)
        if not row:
            return False
        ts = time.time()
        self.db.update_card(card_id, dismissed_at=ts)
        self.db.insert_event(make_event(
            NUDGE_DISMISSED, ts, app="anchor",
            workspace_key=row["workspace_key"],
            payload={"card_id": card_id, "reason": reason}))
        self.db.mark_llm_call_outcome(card_id, dismissed=True)
        if self.notifier is not None:
            try:
                self.notifier.clear(card_id)
            except Exception:
                pass
        anchor = self.db.query_one(
            "SELECT id FROM anchors WHERE card_id = ?", (card_id,))
        if anchor:
            self.db.mark_anchor_dismissed(anchor["id"])
        return True

    # ------------------------------------------------------------------
    def _episode_for(self, workspace_key, departed_at):
        """找最近一个该工作区的 episode。"""
        try:
            row = self.db.query_one(
                "SELECT * FROM episodes WHERE workspace_key = ?"
                " AND ended_at IS NOT NULL ORDER BY ended_at DESC LIMIT 1",
                (workspace_key,))
        except Exception:
            return None
        return dict(row) if row else None


def _summarize_pack(pack):
    """脱敏后的输入摘要（**不含明文内容**）。

    只保留结构与统计量 —— 文件名、URL、标题都可能敏感。
    这样 llm_calls 表即使被导出，也看不到工作内容。
    """
    if not pack:
        return {}
    files = pack.get("files") or []
    web = pack.get("web") or []
    git = pack.get("git") or {}
    app_seq = pack.get("app_sequence") or []
    try:
        from ..pipeline.compress import PROMPT_VERSION

        version = PROMPT_VERSION
    except Exception:
        version = ""
    return {
        "n_files": len(files),
        "n_urls": len(web),
        "n_voice": len(pack.get("voice_notes") or []),
        "n_commits": len(git.get("commits") or []),
        "n_app_switches": len(app_seq),
        "n_evidence": len(pack.get("evidence_ids") or []),
        "duration_sec": (pack.get("episode") or {}).get("duration_sec"),
        "exit_reason": (pack.get("episode") or {}).get("exit_reason"),
        "app_names": sorted(set(s.get("app") for s in app_seq if s.get("app"))),
        "ext_counts": _ext_counts(files),
    }


def _ext_counts(files):
    counts = {}
    for entry in files:
        name = str(entry.get("basename") or "")
        if "." in name:
            ext = name.rsplit(".", 1)[-1].lower()
            counts[ext] = counts.get(ext, 0) + 1
    return counts
