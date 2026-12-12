"""Anchor 主守护进程：采集 → 切分 → 封存 → 卡片 → 调度 → 报告。

运行方式：
    python -m anchor.cli daemon          # 前台运行采集守护
    python -m anchor.cli daemon --bg     # 后台（Windows 下用 start /b）
    python -m anchor.cli report         # 生成今日报告
    python -m anchor.cli cards          # 列出卡片
    python -m anchor.cli seal --manual  # 手动封存当前工作区
    python -m anchor.cli status         # 查看系统状态

设计原则：任何单点故障都不应导致进程退出。所有采集器失败都降级并继续。
"""

from __future__ import print_function

import datetime
import json
import os
import signal
import sys
import threading
import time

from .collectors.aw_client import ActivityWatchClient
from .collectors.editor_state import EditorStateCollector, RecentFileTracker
from .collectors.fs_events import FileWatcher, SnapshotWatcher, is_watchdog_available
from .collectors.git_events import GitWatcher
from .collectors.win_focus import (
    FocusWatcher, is_available as focus_available, is_interactive_session,
)
from .config import as_config
from .metrics.entropy import entropy_by_duration, switch_count
from .metrics.trl import load_events
from .pipeline.compress import CardCompressor
from .pipeline.episode import EpisodeTracker, normalize_app, workspace_key_for
from .pipeline.flow import AnchorFlow
from .pipeline.ledger import LedgerBuilder
from .pipeline.scope import ScopeResolver
from .pipeline.schema import (
    EDITOR_STATE, FILE_CHANGE, FOCUS_CHANGE, GIT_COMMIT, NUDGE_ACCEPTED,
    NUDGE_DISMISSED, NUDGE_SHOWN, VOICE_NOTE, WEB_VISIT, make_event,
)
from .pipeline.scheduler import Scheduler
from .pipeline.seal import ContextBuilder, build_restore_manifest
from .storage.db import get_db
from .storage.privacy import PrivacyFilter
from .storage.vault import CardVault, RestoreScriptBuilder


class AnchorDaemon(object):
    """采集守护进程。"""

    def __init__(self, cfg=None, watch_paths=None):
        self.cfg = as_config(cfg)
        self.db = get_db()
        self.privacy = PrivacyFilter(self.cfg)
        self.classifier = self._make_classifier()
        # 任务身份解析器（按仓库根识别任务，修「频繁切窗就失效」）
        self.scope = ScopeResolver(self.cfg)
        self.episodes = EpisodeTracker(self.cfg, self.db, scope=self.scope)
        self.compressor = CardCompressor(self.cfg, self.privacy)
        self.scheduler = Scheduler(self.db, self.cfg,
                                   regime=self.db.get_setting("regime", "adaptive"))
        self.builder = ContextBuilder(self.db, self.cfg, self.privacy)
        self.vault = CardVault()
        self.restorer = RestoreScriptBuilder()
        self.ledger = LedgerBuilder(self.db, self.cfg)
        self.recent_files = RecentFileTracker()
        self.editor_states = EditorStateCollector([os.getcwd()])

        self.watch_paths = watch_paths or self._default_watch_paths()
        if watch_paths:
            self.watch_paths = self._resolve_watch_paths(watch_paths)
        self.aw = None
        self.focus = None
        self.fs_watcher = None
        self.git_watcher = None
        self._stop = threading.Event()
        self._last_aw_pull = 0.0
        self._pending_cards = []
        self.notifier = None
        self._tray_app = None
        # 弹窗宿主：非模态浮窗，由 daemon 统一埋点
        self._popup_host = None
        self._popped_cards = {}   # card_id -> 上次弹出时刻
        self._last_restore_ts = 0.0
        # 跨天检测：用于在 00:00 自动结算前一天的账本
        self._current_day = time.strftime("%Y-%m-%d")

        # --- 主链路：断点封存 → 卡片生成 → 切回唤醒 ---
        self.flow = AnchorFlow(self.cfg, self.db,
                               compressor=self.compressor,
                               builder=self.builder,
                               vault=self.vault,
                               restorer=self.restorer)
        # 通知器由 daemon 统一创建并共享给主链路
        self.flow.notifier = self._get_notifier()

    # ------------------------------------------------------------------
    def _make_classifier(self):
        from .pipeline.episode import WorkspaceClassifier

        return WorkspaceClassifier(self.cfg)

    def _default_watch_paths(self):
        """默认监听目录：当前工作区 + 常见代码目录 + scope 登记的项目。

        scope.projects 是**关键** —— 用户在多个项目间切换是
        「跨任务切换」最典型的形态，而这些项目目录如果不在监听范围内，
        文件产出事件就采不到，对应的 episode 不会被封存，
        TRL 也就无从计算。
        """
        paths = [os.getcwd()]
        home = os.path.expanduser("~")
        for candidate in ("Documents", "Desktop", "code", "projects", "workspace"):
            full = os.path.join(home, candidate)
            if os.path.isdir(full):
                paths.append(full)

        # scope 登记的项目目录（配置在 config.yaml 的 scope.projects）
        for project in (self.cfg.get_path("scope.projects", []) or []):
            full = project.get("path") if isinstance(project, dict) else project
            if full:
                paths.append(full)

        seen, unique = set(), []
        for path in paths:
            real = os.path.abspath(path)
            if real not in seen and os.path.isdir(real):
                seen.add(real)
                unique.append(real)
        return unique[:12]

    def _resolve_watch_paths(self, extra=None):
        """合并监听目录：默认 ∪ scope.projects ∪ 命令行显式指定。

        **为什么是合并而不是覆盖**：命令行 `--watch` 传入的是「额外要监听的目录」，
        如果它替换掉默认列表，用户就听不到 Documents/Desktop 与
        scope 登记的其它项目 —— 而跨项目切换恰恰是本研究最关心的场景。
        """
        paths = list(self._default_watch_paths())
        for path in (extra or []):
            if path:
                paths.append(path)
        seen, unique = set(), []
        for path in paths:
            try:
                real = os.path.abspath(path)
            except Exception:
                continue
            if real not in seen and os.path.isdir(real):
                seen.add(real)
                unique.append(real)
        return unique

    # ------------------------------------------------------------------
    def start(self):
        """启动所有采集器。"""
        collect = self.cfg.get_path("collect", {}) or {}

        # 主链路的后台线程先起来
        self.flow.start()

        if collect.get("activitywatch_enabled", True):
            self.aw = ActivityWatchClient(collect.get("activitywatch_url"))
            if self.aw.ping():
                print("[anchor] ActivityWatch 已连接: %s" % collect.get("activitywatch_url"))
            else:
                print("[anchor] ActivityWatch 不可用，降级为 Win32 采集")
                self.aw = None

        if collect.get("win_focus_enabled", True) and focus_available():
            self.focus = FocusWatcher(self._on_focus_change)
            self.focus.start()
            if not is_interactive_session():
                print("[anchor] 注意：当前非交互式会话（无前台窗口权限）。")
                print("[anchor]       窗口标题采集精度会下降，建议在交互终端运行，")
                print("[anchor]       或改用 ActivityWatch 作为主采集源。")
            print("[anchor] 前台窗口监听已启动")
        else:
            print("[anchor] 前台窗口监听不可用（仅 Windows 支持）")

        if collect.get("fs_events_enabled", True):
            self._start_fs_watcher()

        if collect.get("git_enabled", True):
            repos = self._find_repos()
            if repos:
                self.git_watcher = GitWatcher(repos, self._on_git_event)
                self.git_watcher.start()
                print("[anchor] Git 监听已启动: %d 个仓库" % len(repos))

        # 启动时对齐当前前台窗口
        if self.focus:
            snapshot = self.focus.snapshot()
            if snapshot.get("app"):
                self._on_focus_change(snapshot)

        return True

    def _start_fs_watcher(self):
        collect = self.cfg.get_path("collect", {}) or {}
        extensions = collect.get("watched_extensions") or []
        ignored = collect.get("ignored_dirs") or []
        if is_watchdog_available():
            self.fs_watcher = FileWatcher(self.watch_paths, self._on_file_event,
                                         extensions, ignored)
            if self.fs_watcher.start():
                print("[anchor] 文件监听已启动（watchdog）: %d 个目录" % len(self.watch_paths))
                return
        self.fs_watcher = SnapshotWatcher(self.watch_paths, self._on_file_event,
                                          extensions, ignored)
        self.fs_watcher.start()
        print("[anchor] 文件监听已启动（快照轮询降级模式）")

    def _find_repos(self):
        """找出监听目录下的 git 仓库。

        有数量上限（默认 20）—— 大目录树全量 walk 很慢，
        而计划任务启动时用户可能已经在等。超限时优先保留
        scope 登记的项目（它们是用户真正在做的）。
        """
        repos = []
        seen = set()
        limit = int(self.cfg.get_path("collect.max_git_repos", 20))
        for path in self.watch_paths:
            for dirpath, dirnames, _ in os.walk(path):
                dirnames[:] = [d for d in dirnames
                               if d.lower() not in ("node_modules", ".venv",
                                                    "venv", "dist", "build")]
                if ".git" in dirnames:
                    real = os.path.abspath(dirpath)
                    if real not in seen:
                        seen.add(real)
                        repos.append(dirpath)
                    dirnames[:] = []
                    if len(repos) >= limit:
                        return repos
        return repos

    def stop(self):
        self._stop.set()
        if self.focus:
            self.focus.stop()
        if self.fs_watcher:
            self.fs_watcher.stop()
        if self.git_watcher:
            self.git_watcher.stop()
        if self._popup_host:
            try:
                self._popup_host.stop()
            except Exception:
                pass
        try:
            self.flow.stop()
        except Exception:
            pass
        closed = self.episodes.flush()
        if closed:
            self._maybe_seal(closed)

    # ------------------------------------------------------------------
    # 采集回调
    # ------------------------------------------------------------------
    def _on_focus_change(self, info):
        ts = info.get("ts") or time.time()
        app = normalize_app(info.get("app"))
        title = info.get("title")
        event = make_event(FOCUS_CHANGE, ts, app=app, window_title=title)
        self.privacy.scrub_event(event)
        # 任务身份：用 ScopeResolver（按仓库根），而不是窗口标题
        event["workspace_key"] = self._scope_key(app, title, None, None)
        self.db.insert_event(event)
        self.editor_states.observe_title(title, ts)
        self.episodes.observe(event)
        # 主链路：检测离开 / 切回
        try:
            self.flow.on_focus_change(event)
        except Exception as exc:
            print("[anchor] 主链路焦点处理失败（已忽略）: %s" % exc)
        self._maybe_show_popup(event)

    def _scope_key(self, app, title, url=None, path=None, repo=None):
        """解析稳定的任务身份。

        优先用仓库根（repo:xxx），其次域名（web:xxx），
        实在学不到才退回窗口标题推导。
        """
        try:
            if repo or path:
                self.scope.observe_file(path, repo, app)
            key = self.scope.resolve(app, title, url, path)
            if key:
                return key
        except Exception:
            pass
        return workspace_key_for(app, title, path, url)

    def _on_aw_activity(self, item):
        ts = item.get("ts")
        if not ts:
            return
        app = normalize_app(item.get("app"))
        url = item.get("url")
        kind = WEB_VISIT if url else FOCUS_CHANGE
        event = make_event(kind, ts, app=app, window_title=item.get("title"), url=url)
        self.privacy.scrub_event(event)
        event["workspace_key"] = self._scope_key(app, item.get("title"), url=url)
        self.db.insert_event(event)
        self.episodes.observe(event)
        self._maybe_show_popup(event)

    def _maybe_show_popup(self, event):
        """聚焦切回某工作区时，把该工作区最近的卡片弹出来。

        `flow._present_cached_card` 已经写好了 shown 埋点，但因为 daemon
        没有常驻 Qt 主循环，它当时发不出窗口。这里在事件循环里补弹。
        同一卡片在冷却期内只弹一次，避免回到同一窗口时反复打扰。
        """
        if event.get("kind") != FOCUS_CHANGE:
            return
        key = event.get("workspace_key") or ""
        if not key:
            return
        now = time.time()
        try:
            anchor = self.db.query_one(
                "SELECT card_id FROM anchors WHERE workspace_key = ?"
                " AND wake_at IS NOT NULL AND card_id IS NOT NULL"
                " ORDER BY wake_at DESC LIMIT 1", (key,))
        except Exception:
            return
        if not anchor or not anchor["card_id"]:
            return
        card_id = anchor["card_id"]
        last = self._popped_cards.get(card_id, 0.0)
        cooldown = float(self.cfg.get_path("flow.popup_cooldown_sec", 600))
        if now - last < cooldown:
            return
        if self._show_popup(card_id):
            self._popped_cards[card_id] = now
            if len(self._popped_cards) > 200:
                self._popped_cards = {card_id: now}

    def _on_file_event(self, info):
        ts = info.get("ts") or time.time()
        path = info.get("path")
        if not path:
            return
        self.recent_files.observe(path, ts)
        from .collectors.editor_state import infer_repo_and_path

        repo, rel = infer_repo_and_path(path)
        event = make_event(FILE_CHANGE, ts, app="file", path=path, repo=repo,
                           payload={"change": info.get("change"),
                                    "kind": info.get("kind")})
        self.privacy.scrub_event(event)
        event["workspace_key"] = self._scope_key("file", None, path=path, repo=repo)
        self.db.insert_event(event)
        self.episodes.observe(event)
        # 主链路：产出 → 隐式采纳 + 精确 TRL
        try:
            self.flow.on_productive_event(event)
        except Exception as exc:
            print("[anchor] 主链路产出处理失败（已忽略）: %s" % exc)

    def _on_git_event(self, info):
        ts = info.get("ts") or time.time()
        kind = info.get("kind")
        event = make_event(kind, ts, app="git", repo=info.get("repo"),
                           payload=info.get("payload") or {})
        self.privacy.scrub_event(event)
        event["workspace_key"] = self._scope_key("git", None,
                                                  path=info.get("repo"),
                                                  repo=info.get("repo"))
        self.db.insert_event(event)
        self.episodes.observe(event)
        try:
            self.flow.on_productive_event(event)
        except Exception as exc:
            print("[anchor] 主链路 git 处理失败（已忽略）: %s" % exc)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    def run(self):
        print("[anchor] 守护进程启动。Ctrl+C 退出。")
        interval = float(self.cfg.get_path("collect.poll_interval", 5.0))
        while not self._stop.is_set():
            try:
                self._pull_activitywatch()
                # 主链路：检查是否有离开够久的工作区需要封存
                self.flow.tick()
                closed = self.episodes.tick()
                if closed:
                    self._maybe_seal(closed)
                self._flush_pending_cards()
                self._check_day_rollover()
            except KeyboardInterrupt:
                break
            except Exception as exc:  # pragma: no cover
                print("[anchor] 主循环异常（已忽略）: %s" % exc)
            self._stop.wait(interval)
        self.stop()
        print("[anchor] 守护进程已退出。")

    def _check_day_rollover(self):
        """跨天时自动结算前一天的产出账本（N4）。

        作为开机自启常驻进程，用户不会记得手动跑 `report --write`。
        没有这一步，vault/daily 会一直空着 —— 而 N4 的产出账本是
        RQ4（H4b：降低「无产出感」）的核心数据源。
        """
        today = time.strftime("%Y-%m-%d")
        if today == self._current_day:
            return
        yesterday = self._current_day
        self._current_day = today
        try:
            base = datetime.datetime.strptime(yesterday, "%Y-%m-%d")
            start = base.timestamp()
            data = self.ledger.build(start, start + 86400)
            path = self.ledger.write(data)
            print("[anchor] 已结算 %s 的产出账本: %s" % (yesterday, path))
        except Exception as exc:
            print("[anchor] 日账本结算失败（已忽略）: %s" % exc)

    def _pull_activitywatch(self):
        """定期从 ActivityWatch 拉取窗口与浏览活动（补充 Win32 钩子拿不到的信息）。"""
        if not self.aw or not self.aw.available:
            return
        now = time.time()
        if now - self._last_aw_pull < 60:
            return
        self._last_aw_pull = now
        try:
            items = self.aw.activity(now - 120, now)
        except Exception as exc:
            print("[anchor] ActivityWatch 拉取失败: %s" % exc)
            return
        for item in items:
            self._on_aw_activity(item)

    # ------------------------------------------------------------------
    # 封存与卡片
    # ------------------------------------------------------------------
    def _maybe_seal(self, episode):
        """episode 关闭后决定是否封存。"""
        require_productive = self.cfg.get_path(
            "episode.require_productive_event", True)
        if require_productive and not episode.get("productive"):
            print("[anchor] episode 无产出，跳过封存: %s" % episode.get("workspace_key"))
            return None

        try:
            self.builder._editor_hint = episode.get("editor") or {}
            pack = self.builder.build(episode)
            card = self.compressor.compress(pack)
            manifest = build_restore_manifest(pack)
        except PermissionError:
            raise
        except Exception as exc:
            print("[anchor] 封存失败: %s" % exc)
            return None

        card.update({
            "episode_id": episode.get("id"),
            "workspace_key": episode.get("workspace_key"),
            "created_at": time.time(),
            "restore_manifest": manifest,
            "evidence": pack.get("evidence_ids") or [],
        })
        card_id = self.db.insert_card(card)
        self.vault.write(card, card_id)
        self.restorer.build(manifest, card_id)
        self._pending_cards.append({"card_id": card_id, "card": card, "episode": episode})
        print("[anchor] 已生成断点卡 #%s: %s" % (
            card_id, (card.get("next_action") or "")[:60]))
        return card_id

    def seal_now(self):
        """手动封存当前工作区（热键/CLI 触发）。"""
        if self.episodes.current is None:
            print("[anchor] 当前没有打开的工作区 episode")
            return None
        episode = dict(self.episodes.current)
        episode["ended_at"] = time.time()
        episode["exit_reason"] = "manual"
        episode.setdefault("productive", 1)
        # 把当前编辑器位置（含标题解析出的行号）一并封进上下文
        try:
            state = self.editor_states.read() or {}
            if state.get("path"):
                episode["editor"] = state
        except Exception:
            pass
        return self._maybe_seal(episode)

    def _flush_pending_cards(self):
        """对待处理卡片执行调度决策（N2）。"""
        if not self._pending_cards:
            return
        remaining = []
        for item in self._pending_cards:
            decision = self.scheduler.decide(item["card"])
            if decision.action == "show":
                self._present(item, decision)
            elif decision.action == "defer":
                item["defer_count"] = item.get("defer_count", 0) + 1
                if item["defer_count"] < 3:
                    remaining.append(item)
                else:
                    self._present(item, decision)
            else:
                print("[anchor] 跳过提示: %s" % decision.reason)
        self._pending_cards = remaining

    def _present(self, item, decision):
        """呈现卡片：写库 + 记录提示事件 + 通知用户。"""
        card = item["card"]
        granularity = decision.granularity
        text = self.scheduler.render_card(card, granularity)
        self.db.update_card(item["card_id"], granularity=granularity,
                            shown_at=time.time())
        self.db.insert_event(make_event(
            NUDGE_SHOWN, time.time(), app="anchor",
            payload={"card_id": item["card_id"], "granularity": granularity,
                     "reason": decision.reason, "features": decision.features}))
        print("[anchor] [提示] %s" % text.replace("\n", " | "))
        self._notify(text, item["card_id"])

    def _notify(self, text, card_id):
        """把提示送到用户面前：优先非模态浮窗，其次托盘/气泡。

        UI 不可用时静默降级为写 inbox 文件 —— 采集链路绝不因缺 GUI 依赖而中断。
        """
        notifier = self._get_notifier()
        if not notifier:
            return False
        try:
            if self._show_popup(card_id, text):
                return True
            if hasattr(notifier, "notify"):
                return notifier.notify(text, card_id=card_id)
            return notifier.notify(text)
        except Exception as exc:
            print("[anchor] 通知失败（已忽略）: %s" % exc)
            return False

    def _get_notifier(self):
        """惰性创建通知器（托盘/气泡），失败返回 False。"""
        if self.notifier is None:
            try:
                from .ui.tray import Notifier

                notifier = Notifier()
                notifier.popup_hook = self._show_state_popup
                self.notifier = notifier
            except Exception:
                self.notifier = False
        return self.notifier

    def _show_state_popup(self, message, state):
        """把状态机微提醒渲染成统一风格的浮窗。"""
        host = self._get_popup_host()
        if not host:
            return False
        try:
            from .ui.tray import CardPanelItem

            lines = [l.strip() for l in (message or "").splitlines() if l.strip()]
            action = lines[-1] if lines else "先休息一下"
            body = "\n".join(lines[:-1]) if len(lines) > 1 else ""
            item = CardPanelItem(
                card_id=None,
                title="Anchor 提醒 · %s" % state,
                body=("%s\n%s" % (body, action)).strip(),
                next_action=action,
                workspace_key="",
                manifest={},
            )
            return host.show(item)
        except Exception as exc:
            print("[anchor] 状态弹窗失败: %s" % exc)
            return False

    # ------------------------------------------------------------------
    # 断点卡弹窗
    # ------------------------------------------------------------------
    def _get_popup_host(self):
        """惰性创建弹窗宿主；GUI 不可用时返回 None（静默降级）。"""
        if self._popup_host is None:
            try:
                from .ui.popup import PopupHost

                host = PopupHost(
                    on_accept=self.accept_card,
                    on_later=self._later_card,
                    on_dismiss=self.dismiss_card,
                    on_auto_hide=self._auto_hide_card,
                )
                try:
                    corner = self.db.get_setting("popup_corner", "")
                    if corner:
                        host.corner = tuple(int(v) for v in corner.split(","))
                except Exception:
                    pass
                if not host.available():
                    self._popup_host = False
                else:
                    self._popup_host = host
            except Exception as exc:
                print("[anchor] 弹窗不可用: %s" % exc)
                self._popup_host = False
        return self._popup_host or None

    def _show_popup(self, card_id, text=None):
        """把一张卡弹成非模态浮窗。返回是否成功。"""
        host = self._get_popup_host()
        if not host:
            return False
        row = self.db.card_by_id(card_id)
        if not row:
            return False
        try:
            from .ui.tray import CardPanelItem

            fields = {}
            try:
                fields = json.loads(row["fields"] or "{}")
            except Exception:
                pass
            body = row["body_md"] or text or ""
            item = CardPanelItem(
                card_id=card_id,
                title="断点卡 · %s" % (row["workspace_key"] or ""),
                body=body,
                next_action=row["next_action"] or fields.get("next_step") or "",
                workspace_key=row["workspace_key"] or "",
                manifest=json.loads(row["restore_manifest"] or "{}"),
            )
            item.granularity = row["granularity"] or ""
            item.degraded = bool(row["degraded"]) if "degraded" in row.keys() else False
            return host.show(item)
        except Exception as exc:
            print("[anchor] 弹窗失败: %s" % exc)
            return False

    def show_popup(self, card_id, text=None):
        """供主链路调用：弹出断点卡浮窗。"""
        return bool(self._show_popup(card_id, text))

    def _later_card(self, card_id):
        """「稍后」：关掉弹窗，卡片留在面板/inbox 里，不算拒斥。"""
        self._close_card_ui(card_id)

    def _save_popup_position(self):
        """记住弹窗位置，下次在用户拖到的地方出现。"""
        if not self._popup_host:
            return
        try:
            pos = self._popup_host.last_position()
            if pos:
                self.db.set_setting("popup_corner", "%d,%d" % (pos[0], pos[1]))
        except Exception:
            pass

    def _auto_hide_card(self, card_id, seen=None):
        """自动消失：记录展示时长与「是否被看见」，不算负面拒斥。

        把「超时」拆成两类，避免把「时机不对」和「信息不对」混为一谈：
        - expired_unseen  ：用户根本没注意到（悬停/激活都没发生）
        - expired_ignored ：看到了但没采取行动
        这直接影响 N2 的自适应择时调优能否定位问题。
        """
        self._close_card_ui(card_id)
        self._save_popup_position()
        outcome = "expired_ignored" if seen else "expired_unseen"
        self.db.insert_event(make_event(
            "nudge_auto_hidden", time.time(), app="anchor",
            payload={"card_id": card_id, "outcome": outcome,
                     "seen": bool(seen)}))

    def _close_card_ui(self, card_id):
        notifier = self._get_notifier()
        if notifier:
            try:
                notifier.clear(card_id)
            except Exception:
                pass

    def _show_card_panel(self, card_id):
        """在托盘里弹出卡片浮窗（查看 / 一键打开 / 忽略）。"""
        row = self.db.card_by_id(card_id)
        if not row:
            print("[anchor] 卡片 #%s 不存在" % card_id)
            return None
        try:
            from .ui.tray import CardPanelItem, TrayApp

            if self._tray_app is None:
                self._tray_app = TrayApp(
                    on_accept=self.accept_card,
                    on_dismiss=self.dismiss_card,
                    on_open_vault=lambda: os.startfile(
                        os.path.join(self.vault.cards_dir))
                    if os.name == "nt" else None)
            # 优先弹非模态浮窗；不可用时回退到托盘面板
            if self._show_popup(card_id):
                return self.db.card_by_id(card_id)
            item = CardPanelItem(
                card_id=card_id,
                title="断点卡 · %s" % (row["workspace_key"] or ""),
                body=row["body_md"] or "",
                next_action=row["next_action"] or "",
                workspace_key=row["workspace_key"] or "",
                manifest=json.loads(row["restore_manifest"] or "{}"),
                on_accept=self.accept_card,
                on_dismiss=self.dismiss_card,
            )
            self._tray_app.notify_card(item)
            return item
        except Exception as exc:
            print("[anchor] 浮窗失败: %s" % exc)
            return None

    def accept_card(self, card_id):
        """用户采纳卡片：重建工作区。"""
        row = self.db.card_by_id(card_id)
        if not row:
            return None
        self._close_card_ui(card_id)
        try:
            manifest = json.loads(row["restore_manifest"] or "{}")
        except Exception:
            manifest = {}
        if not (manifest.get("files") or manifest.get("urls")
                or manifest.get("dirs") or (manifest.get("focus") or {}).get("path")):
            # 旧卡片清单为空：从正文里的路径兜底，保证点击有反应
            from .ui.popup import extract_path

            path = extract_path(row["next_action"] or row["body_md"] or "")
            if path:
                manifest = {"files": [{"path": path, "line": None}],
                            "urls": [], "dirs": [],
                            "focus": {"path": path, "line": None}}
        script = self.restorer.build(manifest, card_id)
        self.db.update_card(card_id, accepted_at=time.time())
        # 真正执行重建脚本（可在配置里关闭，只生成不执行）
        ran, skip_reason = False, None
        now = time.time()
        cooldown = float(self.cfg.get_path("restore.cooldown_sec", 60))
        if not self.cfg.get_path("restore.auto_run", True):
            skip_reason = "auto_run_disabled"
        elif now - self._last_restore_ts < cooldown:
            skip_reason = "cooldown"
        elif not (manifest.get("files") or manifest.get("urls")
                  or manifest.get("dirs")):
            skip_reason = "empty_manifest"
        else:
            self._last_restore_ts = now
            try:
                from .ui.tray import run_restore_script

                ran = run_restore_script(script)
                if not ran:
                    skip_reason = "exec_failed"
            except Exception as exc:
                print("[anchor] 重建脚本执行失败: %s" % exc)
                skip_reason = "exec_error"
        self.db.insert_event(make_event(
            NUDGE_ACCEPTED, now, app="anchor",
            payload={"card_id": card_id, "script": script, "executed": ran,
                     "skip_reason": skip_reason}))
        self.db.insert_event(make_event(
            "restore_executed", now, app="anchor",
            payload={"card_id": card_id, "executed": ran,
                     "skip_reason": skip_reason,
                     "items_expected": len(manifest.get("files") or []) +
                                       len(manifest.get("urls") or [])}))
        print("[anchor] 已生成重建脚本%s: %s%s"
              % ("并执行" if ran else "", script,
                 ("（跳过：%s）" % skip_reason) if skip_reason else ""))
        return script

    def dismiss_card(self, card_id):
        self._close_card_ui(card_id)
        self._save_popup_position()
        self.db.update_card(card_id, dismissed_at=time.time())
        self.db.insert_event(make_event(
            NUDGE_DISMISSED, time.time(), app="anchor",
            payload={"card_id": card_id}))


def install_signal_handlers(daemon):
    def handler(signum, frame):
        print("\n[anchor] 收到信号，正在退出…")
        daemon._stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except Exception:
            pass
