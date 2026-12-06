"""工作区归属与 TaskEpisode 切分。

对应 MVP_SPEC.md §3。核心思想：**任务不是用户标注的，而是从行为里推断出来的**。

归属规则：
- 主工作区集合内的应用 → 归入当前 workspace_key
- 干扰源应用 → 不打断工作区，但计入切换熵
- 切分触发：主工作区 → 非主工作区且停留 > τ；主工作区 A → 主工作区 B；空闲 > 30 分钟
"""

from __future__ import print_function

import os
import re
import time

from ..pipeline.schema import FOCUS_CHANGE, WEB_VISIT, is_producing

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_app(app_name):
    """应用名归一：去扩展名、转小写、压空白。"""
    if not app_name:
        return ""
    name = str(app_name).strip().lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return re.sub(r"\s+", " ", name)


def workspace_key_for(app, title=None, path=None, url=None):
    """由应用/标题/路径推导工作区标识。

    - IDE → 按项目目录名（若有 path）
    - 浏览器 → 按域名
    - 文档 → 按文件名 stem
    """
    app = normalize_app(app)
    if path:
        base = os.path.basename(path)
        stem = os.path.splitext(base)[0]
        if stem:
            return "%s:%s" % (app, stem.lower())
    if url:
        try:
            from urllib.parse import urlsplit

            host = urlsplit(url).netloc.replace("www.", "")
            if host:
                return "web:%s" % host
        except Exception:
            pass
    if title:
        stem = os.path.splitext(str(title).strip())[0]
        stem = _NON_ALNUM.sub("", stem.lower())[:24]
        if stem:
            return "%s:%s" % (app, stem)
    return app or "unknown"


class WorkspaceClassifier(object):
    """判断一个事件属于：主工作区 / 干扰源 / 其他。"""

    def __init__(self, cfg=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        episode_cfg = self.cfg.get_path("episode", {}) or {}
        self.work_apps = set(normalize_app(a) for a in (episode_cfg.get("work_apps") or []))
        self.distractor_apps = set(
            normalize_app(a) for a in (episode_cfg.get("distractor_apps") or [])
        )

    def classify(self, app):
        """返回 'work' / 'distractor' / 'other'。"""
        norm = normalize_app(app)
        if not norm:
            return "other"
        if norm in self.distractor_apps:
            return "distractor"
        if norm in self.work_apps:
            return "work"
        for candidate in self.work_apps:
            if candidate and candidate in norm:
                return "work"
        for candidate in self.distractor_apps:
            if candidate and candidate in norm:
                return "distractor"
        return "other"


class EpisodeTracker(object):
    """维护「当前打开的 episode」并根据事件流做切分。"""

    def __init__(self, cfg=None, db=None, judge=None, scope=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        self.db = db
        self.classifier = WorkspaceClassifier(self.cfg)
        episode_cfg = self.cfg.get_path("episode", {}) or {}
        self.switch_threshold = float(episode_cfg.get("switch_threshold_sec", 480))
        self.idle_threshold = float(episode_cfg.get("idle_threshold_sec", 1800))
        self.require_productive = bool(episode_cfg.get("require_productive_event", True))

        # --- 任务身份解析（修「频繁切窗就失效」）---
        from .scope import ScopeResolver

        self.scope = scope or ScopeResolver(self.cfg)
        # 「短切不断裂」：切走不到这个时长就还回来 → 视为同一任务延续
        self.grace_period = float(
            episode_cfg.get("switch_grace_sec", 90))
        # 最小 episode 时长：比这更短的碎片不算独立任务
        self.min_episode = float(episode_cfg.get("min_episode_sec", 120))

        # --- 语义判别（可选机制变量）---
        self.semantic_judge = bool(episode_cfg.get("semantic_judge", False))
        self.semantic_override = bool(episode_cfg.get("semantic_override", False))
        self.semantic_min_events = int(episode_cfg.get("semantic_min_events", 3))
        self.semantic_cooldown = float(episode_cfg.get("semantic_cooldown_sec", 300))
        self._judge = judge
        self._semantic_cache = {}   # workspace_key -> {verdict, ts}
        self._last_judge_ts = {}    # workspace_key -> 上次判别时间

        self.current = None       # dict: workspace_key, app, started_at, last_ts, productive
        self.last_activity_ts = None
        self._recent_scope = None  # 最近一次的非干扰 scope（用于亲和度判断）
        self._recent_ts = 0.0

    # ------------------------------------------------------------------
    def observe(self, event):
        """喂入一个事件，返回被关闭的 episode（若有）。"""
        closed = None
        ts = event["ts"]
        kind = event["kind"]
        app = normalize_app(event.get("app"))

        role = self.classifier.classify(app)

        if kind in (FOCUS_CHANGE, WEB_VISIT):
            # --- 语义判别优先（若启用且覆盖规则）---
            if self.semantic_judge and self.semantic_override:
                role = self._semantic_role(event, ts) or role

            if role == "distractor":
                # 干扰源：不打断，但更新活跃时间
                self.last_activity_ts = ts
                return None
            if role != "work":
                if self.current and (ts - self.current["last_ts"]) > self.switch_threshold:
                    closed = self._close(ts, "switch")
                self.last_activity_ts = ts
                return closed

            key = self._resolve_scope(event, ts)
            if self.current is None:
                self._open(key, app, ts)
            elif self.current["workspace_key"] != key:
                # --- 身份微调：只是 scope 前缀/粒度变了（名字相同）---
                # 例如 code:anchorproj → repo:anchorproj（学到仓库之后）
                # 这是同一个任务，不应该切 episode。
                if self._same_task(self.current["workspace_key"], key):
                    self.current["workspace_key"] = key
                    self.current["app"] = app
                    self.current["last_ts"] = ts
                    self._recent_scope = key
                    self._recent_ts = ts
                    self.last_activity_ts = ts
                    return None
                # --- 关键：短切不断裂 ---
                # 切走不到 grace_period 又切回来 → 同一任务延续，不关闭 episode
                gap = ts - self.current["last_ts"]
                if gap < self.grace_period and self._affinity_ok(
                        self.current["workspace_key"], key, event, ts):
                    self.current["last_ts"] = ts
                    self.current["app"] = app
                    self._recent_scope = key
                    self._recent_ts = ts
                    self.last_activity_ts = ts
                    return None
                closed = self._close(ts, "switch")
                self._open(key, app, ts)
            else:
                self.current["app"] = app
                self.current["last_ts"] = ts
            self._recent_scope = key
            self._recent_ts = ts

        if is_producing(event):
            if self.current is None:
                key = self._resolve_scope(event, ts)
                self._open(key, app, ts)
            self.current["last_ts"] = ts
            self.current["productive"] += 1
            # 文件事件可以教会我们「这个 app/项目对应哪个仓库」
            self._learn_scope(event, ts)

        self.last_activity_ts = ts
        return closed

    # ------------------------------------------------------------------
    def _resolve_scope(self, event, ts):
        """解析事件的任务身份（优先用稳定的作用域解析器）。"""
        if self.scope is not None and self.scope.enabled:
            key = self.scope.resolve(
                event.get("app"), event.get("window_title"),
                event.get("url"), event.get("path"))
            if key:
                return key
        return event.get("workspace_key") or workspace_key_for(
            event["app"], event.get("window_title"), event.get("path"),
            event.get("url"))

    def _learn_scope(self, event, ts):
        """从文件事件学习项目身份映射。"""
        if self.scope is None:
            return
        try:
            self.scope.observe_file(event.get("path"), event.get("repo"),
                                    event.get("app"), ts)
        except Exception:
            pass

    def _same_task(self, scope_a, scope_b):
        """两个 scope 是不是**同一个任务**（身份只是粒度不同）。

        典型场景：ScopeResolver 还没学到仓库时给 "code:anchorproj"，
        学到之后给 "repo:anchorproj" —— 名字部分相同，是同一个任务。
        """
        if not scope_a or not scope_b:
            return False
        if scope_a == scope_b:
            return True
        name_a = scope_a.split(":", 1)[-1]
        name_b = scope_b.split(":", 1)[-1]
        return bool(name_a) and name_a == name_b

    def _affinity_ok(self, scope_a, scope_b, event, ts):
        """判断两个 scope 是否属于同一任务。

        三层：
        1. 规则亲和度（结构信号）—— same → 延续；different → 不同任务
        2. LLM 语义亲和度 —— 规则判为 related（存疑）时才调用
        3. 兜底 —— 任何异常都按「延续」处理（宁可不断裂，也不要碎片化）
        """
        if self.scope is None:
            return True
        try:
            verdict = self.scope.affinity(scope_a, scope_b)
        except Exception:
            return True
        if verdict == "same":
            return True
        if verdict == "different":
            # 规则明确判定为不同任务（不同项目 / 不同站点）
            # → 这是真的切换，不该合并。
            # 「走神两分钟又回来」的情况由 grace_period 单独处理，
            # 不该在这里混为一谈。
            return False
        # related → 存疑，交给 LLM 判断
        if self.semantic_affinity_enabled():
            try:
                result = self._affinity_judge(scope_a, scope_b, event, ts)
                if result == "continue":
                    return True
                if result == "new":
                    return False
            except Exception:
                return True
        return True

    def semantic_affinity_enabled(self):
        mode = self.cfg.get_path("scope.affinity_llm_mode") or \
            self.cfg.get_path("seal.llm_mode", "none")
        return mode in ("cloud", "local")

    def _affinity_judge(self, scope_a, scope_b, event, ts):
        """用 LLM 判断语义延续关系。"""
        from .scope import AffinityJudge

        if not hasattr(self, "_affinity_judge_obj") or self._affinity_judge_obj is None:
            self._affinity_judge_obj = AffinityJudge(self.cfg)
        judge = self._affinity_judge_obj

        first = self._segments_for(scope_a)
        second = self._segments_for(scope_b)
        if not first or not second:
            return "unknown"
        return judge.judge(scope_a, scope_b, first, second, ts)

    def _segments_for(self, scope):
        """从最近事件里取出某个 scope 的标题片段（供 LLM 判断）。"""
        if self.db is None:
            return []
        try:
            rows = self.db.events_between(0, time.time() + 1,
                                          kinds=[FOCUS_CHANGE, WEB_VISIT])
        except Exception:
            return []
        out = []
        for row in rows[-20:]:
            title = row["window_title"] or ""
            url = row["url"] or ""
            if title or url:
                out.append("%s %s" % (title, url))
        return out[-5:]

    # ------------------------------------------------------------------
    def _semantic_role(self, event, ts):
        """用语义判别器决定这段活动是工作还是干扰。

        带缓存与冷却，避免每个事件都调 LLM。
        返回 'work' / 'distractor' / None（无法判定时沿用规则）。
        """
        if self._judge is None:
            from .judge import SemanticClassifier

            self._judge = SemanticClassifier(self.cfg)

        key = event.get("workspace_key") or normalize_app(event.get("app"))
        cached = self._semantic_cache.get(key)
        if cached and (ts - cached["ts"]) < self.semantic_cooldown:
            return cached["role"]

        last = self._last_judge_ts.get(key)
        if last and (ts - last) < self.semantic_cooldown:
            return None

        window = self._recent_window(event, limit=self.semantic_min_events * 3)
        if len(window) < self.semantic_min_events:
            return None

        try:
            verdict = self._judge.judge_activity(window)
        except PermissionError:
            raise
        except Exception:
            return None

        self._last_judge_ts[key] = ts
        role = None
        if verdict.get("verdict") == "work":
            role = "work"
        elif verdict.get("verdict") == "distraction":
            role = "distractor"
        if role:
            self._semantic_cache[key] = {"role": role, "ts": ts,
                                         "reason": verdict.get("reason", ""),
                                         "source": verdict.get("source", "")}
        return role

    def _recent_window(self, event, limit=9):
        """取最近的活动事件（含当前事件）作为判别输入。"""
        if self.db is None:
            return [event]
        try:
            rows = self.db.events_between(
                event["ts"] - 300, event["ts"] + 1,
                kinds=[FOCUS_CHANGE, WEB_VISIT])
        except Exception:
            return [event]
        events = [{
            "ts": row["ts"], "app": row["app"],
            "window_title": row["window_title"], "url": row["url"],
        } for row in rows]
        events.append({
            "ts": event["ts"], "app": event.get("app"),
            "window_title": event.get("window_title"), "url": event.get("url"),
        })
        return events[-limit:]

    # ------------------------------------------------------------------
    def tick(self, now=None):
        """周期性调用：处理空闲关闭与超时切分。"""
        now = now or time.time()
        if self.current is None:
            return None
        if (now - self.current["last_ts"]) > self.idle_threshold:
            return self._close(now, "idle")
        return None

    def flush(self, now=None):
        """强制关闭当前 episode（程序退出时调用）。"""
        if self.current is None:
            return None
        return self._close(now or time.time(), "explicit")

    # ------------------------------------------------------------------
    def rebuild_from_events(self, db, start_ts, end_ts):
        """从已有事件流重建 episode 记录。

        用途：
        - 补齐历史数据（守护进程未开启 episode 跟踪的时段）
        - 从导入的第三方日志（ActivityWatch / Rescuetime）派生 episode
        - 论文复现时重跑切分逻辑

        幂等：已存在的 episode 不会被重复插入。
        """
        import json

        rows = db.events_between(start_ts, end_ts)
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            events.append({
                "ts": row["ts"], "kind": row["kind"], "app": row["app"],
                "window_title": row["window_title"], "url": row["url"],
                "path": row["path"], "repo": row["repo"], "payload": payload,
                "workspace_key": row["workspace_key"],
            })
        events.sort(key=lambda e: e["ts"])

        existing = set()
        for episode in db.episodes_between(start_ts, end_ts):
            existing.add((round(episode["started_at"], 3), episode["workspace_key"]))

        tracker = EpisodeTracker(self.cfg, db=None)
        tracker.db = None  # 不写库，只做切分
        created = []
        for event in events:
            closed = tracker.observe(event)
            if closed:
                created.append(closed)
        final = tracker.flush()
        if final:
            created.append(final)

        inserted = []
        for episode in created:
            key = (round(episode["started_at"], 3), episode["workspace_key"])
            if key in existing:
                continue
            episode_id = db.insert_episode(
                episode["workspace_key"], episode["started_at"], episode["ended_at"],
                anchor_app=episode["app"], exit_reason=episode["exit_reason"],
                productive_events=episode["productive"])
            inserted.append(episode_id)
        return inserted

    # ------------------------------------------------------------------
    def _open(self, key, app, ts):
        self.current = {
            "workspace_key": key,
            "app": app,
            "started_at": ts,
            "last_ts": ts,
            "productive": 0,
        }
        if self.db:
            try:
                self.db.insert_episode(key, ts, None, anchor_app=app,
                                       exit_reason=None, productive_events=0)
            except Exception:
                pass

    def _close(self, ts, reason):
        if self.current is None:
            return None
        ep = dict(self.current)
        ep["ended_at"] = ts
        ep["exit_reason"] = reason
        duration = ts - ep["started_at"]
        self.current = None

        # --- 碎片 episode 直接丢弃 ---
        # 比 min_episode 还短的片段不算独立任务：
        # 它既不该进数据库，也不该触发封存（否则频繁切窗会疯狂调 LLM）。
        if duration < self.min_episode:
            ep["discarded"] = True
            return None

        if self.db:
            try:
                episode_id = self.db.insert_episode(
                    ep["workspace_key"], ep["started_at"], ts,
                    anchor_app=ep["app"], exit_reason=reason,
                    productive_events=ep["productive"],
                )
                ep["id"] = episode_id
            except Exception:
                ep["id"] = None
        return ep
