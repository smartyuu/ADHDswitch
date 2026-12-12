"""SQLite 存储层：事件、episode、卡片、设置。

设计原则：
- 单文件数据库，随项目目录走，方便备份与迁移。
- 写入采用 WAL 模式 + 批量提交，避免频繁 fsync 影响前台使用。
- 任何写入异常都不应让采集进程崩溃（静默降级 + 计数）。
"""

from __future__ import print_function

import json
import os
import sqlite3
import threading
import time

from ..config import DB_PATH, as_config

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  app TEXT,
  window_title TEXT,
  url TEXT,
  path TEXT,
  repo TEXT,
  payload TEXT,
  workspace_key TEXT,
  sensitivity INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);
CREATE INDEX IF NOT EXISTS idx_events_ws ON events(workspace_key, ts);
CREATE INDEX IF NOT EXISTS idx_events_path ON events(path, ts);

CREATE TABLE IF NOT EXISTS episodes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workspace_key TEXT NOT NULL,
  started_at REAL NOT NULL,
  ended_at REAL NOT NULL,
  anchor_app TEXT,
  task_label TEXT,
  exit_reason TEXT,
  sealed_card_id INTEGER,
  productive_events INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_episodes_started ON episodes(started_at);
CREATE INDEX IF NOT EXISTS idx_episodes_ws ON episodes(workspace_key, started_at);

CREATE TABLE IF NOT EXISTS cards (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at REAL NOT NULL,
  episode_id INTEGER,
  workspace_key TEXT,
  granularity TEXT,
  body_md TEXT,
  next_action TEXT,
  restore_manifest TEXT,
  evidence TEXT,
  fidelity REAL,
  confidence REAL,
  shown_at REAL,
  accepted_at REAL,
  dismissed_at REAL,
  -- --- 新增：结构化字段与生成元信息（见 card_schema.py）---
  fields TEXT,
  method TEXT,
  prompt_version TEXT,
  degraded INTEGER DEFAULT 0,
  degrade_reason TEXT,
  llm_latency_ms INTEGER,
  issues TEXT,
  -- 唤醒时点（用户回到该工作区的时刻）
  wake_at REAL,
  -- 精确 TRL：唤醒 → 首次有效产出
  trl_exact REAL,
  -- 采纳方式：explicit（点了）/ implicit（有产出即视为采纳）/ none
  adopt_kind TEXT
);
CREATE INDEX IF NOT EXISTS idx_cards_created ON cards(created_at);
CREATE INDEX IF NOT EXISTS idx_cards_ws ON cards(workspace_key, created_at);

-- LLM 调用元信息（误差分析用）
CREATE TABLE IF NOT EXISTS llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  card_id INTEGER,
  episode_id INTEGER,
  workspace_key TEXT,
  mode TEXT,
  model TEXT,
  prompt_version TEXT,
  -- 脱敏后的输入摘要（不含明文内容，只留结构与统计）
  input_summary TEXT,
  input_chars INTEGER,
  -- 原始输出（截断存储）
  raw_output TEXT,
  -- 解析后的结构
  parsed_fields TEXT,
  latency_ms INTEGER,
  ok INTEGER DEFAULT 0,
  degraded INTEGER DEFAULT 0,
  degrade_reason TEXT,
  issues TEXT,
  fidelity REAL,
  -- 后续是否被用户采纳
  accepted INTEGER DEFAULT 0,
  dismissed INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_ts ON llm_calls(ts);
CREATE INDEX IF NOT EXISTS idx_llm_calls_card ON llm_calls(card_id);

-- 锚点状态机：记录「离开 → 封存 → 唤醒」的完整生命周期
CREATE TABLE IF NOT EXISTS anchors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  workspace_key TEXT NOT NULL,
  episode_id INTEGER,
  -- departed_at: 离开该工作区的时刻（TRL 起点）
  departed_at REAL NOT NULL,
  -- sealed_at: 封存完成时刻
  sealed_at REAL,
  -- card_id: 关联卡片
  card_id INTEGER,
  -- wake_at: 用户回到该工作区的时刻
  wake_at REAL,
  -- shown_at: 卡片呈现给用户的时刻
  shown_at REAL,
  -- first_output_at: 唤醒后首次有效产出的时刻
  first_output_at REAL,
  -- adopted / dismissed
  adopted INTEGER DEFAULT 0,
  dismissed INTEGER DEFAULT 0,
  adopt_kind TEXT,
  -- 精确 TRL = first_output_at - wake_at
  trl_exact REAL,
  -- trl_total = first_output_at - departed_at（总中断时长）
  trl_total REAL,
  -- 实验臂（baseline / static_card / adaptive_card）
  mode TEXT,
  status TEXT DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS idx_anchors_ws ON anchors(workspace_key, departed_at);
CREATE INDEX IF NOT EXISTS idx_anchors_status ON anchors(status, departed_at);

CREATE TABLE IF NOT EXISTS restores (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  card_id INTEGER NOT NULL,
  executed_at REAL NOT NULL,
  items_opened INTEGER,
  items_expected INTEGER,
  matched REAL
);

CREATE TABLE IF NOT EXISTS settings (
  k TEXT PRIMARY KEY,
  v TEXT
);

CREATE TABLE IF NOT EXISTS daily_stats (
  day TEXT PRIMARY KEY,
  payload TEXT
);
"""


class Database(object):
    """线程安全的 SQLite 封装。"""

    def __init__(self, path=None):
        self.path = path or DB_PATH
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._pending = []
        self._last_flush = time.time()
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent)
        self._init_schema()

    # -- 连接管理 ------------------------------------------------------
    @property
    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = conn
        return conn

    def _init_schema(self):
        self.conn.executescript(SCHEMA_SQL)
        self._migrate()
        self.conn.commit()

    def _migrate(self):
        """给已有数据库补齐新增列（SQLite 的 ALTER TABLE ADD COLUMN 是幂等的）。

        只做加列，不改已有列 —— 保证用户已有的数据不丢。
        """
        additions = {
            "cards": [
                ("fields", "TEXT"),
                ("method", "TEXT"),
                ("prompt_version", "TEXT"),
                ("degraded", "INTEGER DEFAULT 0"),
                ("degrade_reason", "TEXT"),
                ("llm_latency_ms", "INTEGER"),
                ("issues", "TEXT"),
                ("wake_at", "REAL"),
                ("trl_exact", "REAL"),
                ("adopt_kind", "TEXT"),
            ],
            "anchors": [
                ("mode", "TEXT"),
                # generation_id：同一工作区每次「离开→封存」的代号。
                # 用它可以取消过期封存任务，避免旧卡片覆盖最新现场。
                ("generation_id", "INTEGER"),
                ("stale", "INTEGER DEFAULT 0"),
            ],
        }
        for table, columns in additions.items():
            try:
                existing = set()
                for row in self.conn.execute("PRAGMA table_info(%s)" % table):
                    existing.add(row["name"])
            except Exception:
                continue
            for name, decl in columns:
                if name in existing:
                    continue
                try:
                    self.conn.execute(
                        "ALTER TABLE %s ADD COLUMN %s %s" % (table, name, decl))
                except Exception as exc:  # pragma: no cover
                    print("[anchor] 迁移 %s.%s 失败: %s" % (table, name, exc))

    # -- 写入 ----------------------------------------------------------
    def insert_event(self, event):
        """写入单个事件（立即提交，用于低频关键事件）。"""
        with self._write_lock:
            try:
                self.conn.execute(
                    "INSERT INTO events (ts, kind, app, window_title, url, path, repo,"
                    " payload, workspace_key, sensitivity) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        event["ts"], event["kind"], event.get("app"),
                        event.get("window_title"), event.get("url"), event.get("path"),
                        event.get("repo"),
                        json.dumps(event.get("payload") or {}, ensure_ascii=False),
                        event.get("workspace_key") or "",
                        int(event.get("sensitivity") or 0),
                    ),
                )
                self.conn.commit()
                return True
            except Exception as exc:  # pragma: no cover
                print("[anchor] 事件写入失败: %s" % exc)
                return False

    def insert_events(self, events):
        """批量写入（采集热路径使用）。"""
        if not events:
            return 0
        rows = [
            (
                e["ts"], e["kind"], e.get("app"), e.get("window_title"), e.get("url"),
                e.get("path"), e.get("repo"),
                json.dumps(e.get("payload") or {}, ensure_ascii=False),
                e.get("workspace_key") or "", int(e.get("sensitivity") or 0),
            )
            for e in events
        ]
        with self._write_lock:
            try:
                self.conn.executemany(
                    "INSERT INTO events (ts, kind, app, window_title, url, path, repo,"
                    " payload, workspace_key, sensitivity) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                self.conn.commit()
                return len(rows)
            except Exception as exc:  # pragma: no cover
                print("[anchor] 批量写入失败: %s" % exc)
                return 0

    # -- 查询 ----------------------------------------------------------
    def query(self, sql, params=()):
        return self.conn.execute(sql, params).fetchall()

    def query_one(self, sql, params=()):
        return self.conn.execute(sql, params).fetchone()

    def events_between(self, start_ts, end_ts, kinds=None, workspace_key=None):
        sql = "SELECT * FROM events WHERE ts >= ? AND ts < ?"
        params = [start_ts, end_ts]
        if kinds:
            sql += " AND kind IN (%s)" % ",".join("?" * len(kinds))
            params.extend(kinds)
        if workspace_key:
            sql += " AND workspace_key = ?"
            params.append(workspace_key)
        sql += " ORDER BY ts ASC"
        return self.query(sql, params)

    def last_event(self, kind=None, workspace_key=None):
        sql = "SELECT * FROM events"
        clauses, params = [], []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if workspace_key:
            clauses.append("workspace_key = ?")
            params.append(workspace_key)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC LIMIT 1"
        return self.query_one(sql, params)

    # -- episode -------------------------------------------------------
    def insert_episode(self, workspace_key, started_at, ended_at, anchor_app=None,
                       task_label=None, exit_reason=None, productive_events=0):
        with self._write_lock:
            cur = self.conn.execute(
                "INSERT INTO episodes (workspace_key, started_at, ended_at, anchor_app,"
                " task_label, exit_reason, productive_events) VALUES (?,?,?,?,?,?,?)",
                (workspace_key, started_at, ended_at, anchor_app, task_label,
                 exit_reason, productive_events),
            )
            self.conn.commit()
            return cur.lastrowid

    def open_episode(self, workspace_key=None):
        """返回当前未关闭的 episode（没有则 None）。"""
        return self.query_one(
            "SELECT * FROM episodes WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
        )

    def episodes_between(self, start_ts, end_ts):
        return self.query(
            "SELECT * FROM episodes WHERE started_at < ? AND (ended_at IS NULL OR ended_at > ?)"
            " ORDER BY started_at ASC",
            (end_ts, start_ts),
        )

    def episodes_ended_between(self, start_ts, end_ts):
        return self.query(
            "SELECT * FROM episodes WHERE ended_at >= ? AND ended_at < ? ORDER BY ended_at ASC",
            (start_ts, end_ts),
        )

    # -- 卡片 ----------------------------------------------------------
    def insert_card(self, card):
        with self._write_lock:
            cur = self.conn.execute(
                "INSERT INTO cards (created_at, episode_id, workspace_key, granularity,"
                " body_md, next_action, restore_manifest, evidence, fidelity, confidence,"
                " fields, method, prompt_version, degraded, degrade_reason,"
                " llm_latency_ms, issues)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    card.get("created_at", time.time()), card.get("episode_id"),
                    card.get("workspace_key"), card.get("granularity"),
                    card.get("body_md"), card.get("next_action"),
                    json.dumps(card.get("restore_manifest") or {}, ensure_ascii=False),
                    json.dumps(card.get("evidence") or [], ensure_ascii=False),
                    card.get("fidelity"), card.get("confidence"),
                    json.dumps(card.get("fields") or {}, ensure_ascii=False),
                    card.get("method"), card.get("prompt_version"),
                    int(bool(card.get("degraded"))), card.get("degrade_reason"),
                    card.get("latency_ms"),
                    json.dumps(card.get("issues") or [], ensure_ascii=False),
                ),
            )
            self.conn.commit()
            return cur.lastrowid

    def update_card(self, card_id, **fields):
        if not fields:
            return
        # 白名单：防止拼错列名导致 SQL 错误
        allowed = {
            "granularity", "shown_at", "accepted_at", "dismissed_at",
            "wake_at", "trl_exact", "adopt_kind", "body_md", "next_action",
            "fidelity", "confidence", "method", "prompt_version", "degraded",
            "degrade_reason", "llm_latency_ms",
        }
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append("%s = ?" % key)
            params.append(value)
        if not sets:
            return
        params.append(card_id)
        with self._write_lock:
            self.conn.execute("UPDATE cards SET %s WHERE id = ?" % ", ".join(sets), params)
            self.conn.commit()

    def recent_cards(self, limit=20, since_ts=None):
        sql = "SELECT * FROM cards"
        params = []
        if since_ts:
            sql += " WHERE created_at >= ?"
            params.append(since_ts)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return self.query(sql, params)

    def card_by_id(self, card_id):
        return self.query_one("SELECT * FROM cards WHERE id = ?", (card_id,))

    def pending_cards(self, workspace_key=None, since_ts=None):
        """尚未呈现给用户的卡片（切回唤醒时优先读这些）。"""
        sql = "SELECT * FROM cards WHERE shown_at IS NULL"
        params = []
        if workspace_key:
            sql += " AND workspace_key = ?"
            params.append(workspace_key)
        if since_ts:
            sql += " AND created_at >= ?"
            params.append(since_ts)
        sql += " ORDER BY created_at DESC"
        return self.query(sql, params)

    def latest_card_for(self, workspace_key, before_ts=None):
        """某个工作区在某时刻之前的最近一张卡片（切回时读缓存用）。"""
        sql = "SELECT * FROM cards WHERE workspace_key = ?"
        params = [workspace_key]
        if before_ts is not None:
            sql += " AND created_at <= ?"
            params.append(before_ts)
        sql += " ORDER BY created_at DESC LIMIT 1"
        return self.query_one(sql, params)

    # -- LLM 调用元信息 ------------------------------------------------
    def insert_llm_call(self, record):
        """记录一次 LLM 调用（误差分析的唯一数据源）。"""
        with self._write_lock:
            cur = self.conn.execute(
                "INSERT INTO llm_calls (ts, card_id, episode_id, workspace_key, mode,"
                " model, prompt_version, input_summary, input_chars, raw_output,"
                " parsed_fields, latency_ms, ok, degraded, degrade_reason, issues,"
                " fidelity, accepted, dismissed)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record.get("ts", time.time()), record.get("card_id"),
                    record.get("episode_id"), record.get("workspace_key"),
                    record.get("mode"), record.get("model"),
                    record.get("prompt_version"),
                    record.get("input_summary"), record.get("input_chars"),
                    record.get("raw_output"), record.get("parsed_fields"),
                    record.get("latency_ms"), int(bool(record.get("ok"))),
                    int(bool(record.get("degraded"))),
                    record.get("degrade_reason"), record.get("issues"),
                    record.get("fidelity"), int(bool(record.get("accepted"))),
                    int(bool(record.get("dismissed"))),
                ),
            )
            self.conn.commit()
            return cur.lastrowid

    def llm_calls(self, start_ts=None, end_ts=None, limit=None):
        sql = "SELECT * FROM llm_calls"
        params = []
        clauses = []
        if start_ts is not None:
            clauses.append("ts >= ?")
            params.append(start_ts)
        if end_ts is not None:
            clauses.append("ts < ?")
            params.append(end_ts)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts ASC"
        if limit:
            sql += " LIMIT %d" % int(limit)
        return self.query(sql, params)

    def mark_llm_call_outcome(self, card_id, accepted=False, dismissed=False):
        """回填卡片对应的 LLM 调用是否被采纳。"""
        if not card_id:
            return 0
        with self._write_lock:
            cur = self.conn.execute(
                "UPDATE llm_calls SET accepted = ?, dismissed = ? WHERE card_id = ?",
                (int(bool(accepted)), int(bool(dismissed)), card_id))
            self.conn.commit()
            return cur.rowcount

    # -- 锚点状态机 ---------------------------------------------------
    def open_anchor(self, workspace_key, departed_at, episode_id=None, mode=None):
        """记录一次「离开工作区」。返回 anchor id。

        `generation_id` 取该工作区历史最大值 +1：
        同一工作区每次重新离开都会递增，旧的未完成封存据此判定过期。
        """
        with self._write_lock:
            generation = 1
            try:
                row = self.conn.execute(
                    "SELECT MAX(generation_id) AS g FROM anchors"
                    " WHERE workspace_key = ?", (workspace_key,)).fetchone()
                generation = int((row["g"] if row else 0) or 0) + 1
            except Exception:
                pass
            cur = self.conn.execute(
                "INSERT INTO anchors (workspace_key, episode_id, departed_at, mode,"
                " status, generation_id) VALUES (?,?,?,?,'sealing',?)",
                (workspace_key, episode_id, departed_at, mode, generation))
            self.conn.commit()
            return cur.lastrowid

    def anchor_by_id(self, anchor_id):
        row = self.query_one("SELECT * FROM anchors WHERE id = ?", (anchor_id,))
        return dict(row) if row else None

    def mark_anchor_stale(self, anchor_id, reason="superseded"):
        """把一次封存标记为过期（新回合已开始，结果不应覆盖最新现场）。"""
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET stale = 1, status = 'stale' WHERE id = ?",
                (anchor_id,))
            self.conn.commit()

    def anchor_is_stale(self, anchor_id):
        row = self.query_one(
            "SELECT stale, status FROM anchors WHERE id = ?", (anchor_id,))
        if not row:
            return True
        return bool(row["stale"]) or row["status"] == "stale"

    def seal_anchor(self, anchor_id, sealed_at, card_id):
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET sealed_at = ?, card_id = ?, status = 'sealed'"
                " WHERE id = ?", (sealed_at, card_id, anchor_id))
            self.conn.commit()

    def wake_anchor(self, workspace_key, wake_at):
        """标记某工作区被唤醒（用户回来了）。返回 anchor dict 或 None。"""
        row = self.query_one(
            "SELECT * FROM anchors WHERE workspace_key = ? AND wake_at IS NULL"
            " AND status IN ('sealed','sealing') ORDER BY departed_at DESC LIMIT 1",
            (workspace_key,))
        if not row:
            return None
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET wake_at = ?, status = 'woken' WHERE id = ?",
                (wake_at, row["id"]))
            self.conn.commit()
        result = dict(row)
        result["wake_at"] = wake_at
        result["status"] = "woken"
        return result

    def record_output(self, workspace_key, output_ts):
        """记录唤醒后该工作区的首次有效产出，并算出精确 TRL。"""
        row = self.query_one(
            "SELECT * FROM anchors WHERE workspace_key = ? AND wake_at IS NOT NULL"
            " AND first_output_at IS NULL ORDER BY wake_at DESC LIMIT 1",
            (workspace_key,))
        if not row:
            return None
        wake_at = row["wake_at"]
        trl_exact = max(0.0, output_ts - wake_at)
        trl_total = max(0.0, output_ts - row["departed_at"])
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET first_output_at = ?, trl_exact = ?, trl_total = ?,"
                " status = 'completed' WHERE id = ?",
                (output_ts, trl_exact, trl_total, row["id"]))
            self.conn.commit()
        result = dict(row)
        result.update({"first_output_at": output_ts, "trl_exact": trl_exact,
                       "trl_total": trl_total, "status": "completed"})
        return result

    def mark_anchor_adopted(self, anchor_id, adopt_kind="explicit"):
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET adopted = 1, adopt_kind = ? WHERE id = ?",
                (adopt_kind, anchor_id))
            self.conn.commit()

    def mark_anchor_dismissed(self, anchor_id):
        with self._write_lock:
            self.conn.execute(
                "UPDATE anchors SET dismissed = 1 WHERE id = ?", (anchor_id,))
            self.conn.commit()

    def anchors_between(self, start_ts, end_ts):
        return self.query(
            "SELECT * FROM anchors WHERE departed_at >= ? AND departed_at < ?"
            " ORDER BY departed_at ASC", (start_ts, end_ts))

    def open_anchors(self):
        """尚未唤醒的锚点（用于重启后恢复状态）。"""
        return self.query(
            "SELECT * FROM anchors WHERE wake_at IS NULL AND card_id IS NOT NULL"
            " ORDER BY departed_at DESC")

    # -- 研究级导出用的查询 --------------------------------------------
    def cards_between(self, start_ts, end_ts):
        """时间区间内的卡片（按创建时间）。"""
        return self.query(
            "SELECT * FROM cards WHERE created_at >= ? AND created_at < ?"
            " ORDER BY created_at ASC", (start_ts, end_ts))

    def llm_calls_between(self, start_ts, end_ts):
        """时间区间内的 LLM 调用记录（误差分析主数据源）。"""
        return self.query(
            "SELECT * FROM llm_calls WHERE ts >= ? AND ts < ?"
            " ORDER BY ts ASC", (start_ts, end_ts))

    def trl_records_between(self, start_ts, end_ts):
        """TRL 记录（episode 维度：离开→返回→产出）。

        每条 episode 展开成一行：
            trl_prod   = 离开时刻 → 首次产出
            trl_return = 返回时刻 → 首次产出
        """
        episodes = self.episodes_between(start_ts, end_ts)
        if not episodes:
            return []
        rows = []
        for ep in episodes:
            if not ep["ended_at"]:
                continue
            ep_id = ep["id"]
            # 该 episode 之后的首次产出
            output = self.query_one(
                "SELECT MIN(ts) AS ts FROM events WHERE ts >= ? AND ts < ?"
                " AND kind IN ('file_change','git_event')",
                (ep["ended_at"], ep["ended_at"] + 86400))
            out_ts = output["ts"] if output else None
            # 返回时刻（离开后第一次回到同一工作区）
            back = self.query_one(
                "SELECT MIN(ts) AS ts FROM events WHERE ts > ? AND ts < ?"
                " AND workspace_key = ? AND kind IN ('focus_change','web_visit')",
                (ep["ended_at"], ep["ended_at"] + 86400,
                 ep["workspace_key"]))
            back_ts = back["ts"] if back else None
            rows.append({
                "episode_id": ep_id,
                "workspace_key": ep["workspace_key"],
                "ended_at": ep["ended_at"],
                "returned_at": back_ts,
                "output_at": out_ts,
                "trl_prod": (out_ts - ep["ended_at"])
                if (out_ts and out_ts > ep["ended_at"]) else None,
                "trl_return": (out_ts - back_ts)
                if (out_ts and back_ts and out_ts > back_ts) else None,
                "never_returned": back_ts is None,
                "capped": (out_ts is None),
            })
        return rows

    # -- 设置 ----------------------------------------------------------
    def set_setting(self, key, value):
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO settings (k, v) VALUES (?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self.conn.commit()

    def get_setting(self, key, default=None):
        row = self.query_one("SELECT v FROM settings WHERE k = ?", (key,))
        if not row:
            return default
        try:
            return json.loads(row["v"])
        except Exception:
            return default

    # -- 每日统计 ------------------------------------------------------
    def put_daily_stat(self, day, payload):
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO daily_stats (day, payload) VALUES (?,?) "
                "ON CONFLICT(day) DO UPDATE SET payload=excluded.payload",
                (day, json.dumps(payload, ensure_ascii=False)),
            )
            self.conn.commit()

    def get_daily_stat(self, day):
        row = self.query_one("SELECT payload FROM daily_stats WHERE day = ?", (day,))
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except Exception:
            return None

    # -- 维护 ----------------------------------------------------------
    def vacuum_retention(self, cfg=None):
        """按留存策略降级/清理旧数据。返回处理条数。"""
        cfg = as_config(cfg)
        now = time.time()
        raw_days = cfg.get_path("privacy.raw_retention_days", 30)
        diff_days = cfg.get_path("privacy.diff_retention_days", 7)
        changed = 0
        with self._write_lock:
            if raw_days and raw_days > 0:
                cutoff = now - raw_days * 86400
                changed += self.conn.execute(
                    "UPDATE events SET window_title = '[expired]', url = '[expired]'"
                    " WHERE ts < ? AND (window_title IS NOT NULL AND window_title <> '[expired]')",
                    (cutoff,),
                ).rowcount
            if diff_days and diff_days > 0:
                cutoff = now - diff_days * 86400
                changed += self.conn.execute(
                    "UPDATE events SET payload = '{}'"
                    " WHERE ts < ? AND kind IN ('git_diff','file_change') AND payload <> '{}'",
                    (cutoff,),
                ).rowcount
            self.conn.commit()
        return changed

    def wipe(self, before_ts=None):
        """删除全部或指定时间之前的数据（隐私功能）。"""
        with self._write_lock:
            if before_ts is None:
                for table in ("events", "episodes", "cards", "restores",
                              "daily_stats", "llm_calls", "anchors"):
                    self.conn.execute("DELETE FROM %s" % table)
            else:
                self.conn.execute("DELETE FROM events WHERE ts < ?", (before_ts,))
                self.conn.execute("DELETE FROM episodes WHERE started_at < ?", (before_ts,))
                self.conn.execute("DELETE FROM cards WHERE created_at < ?", (before_ts,))
                self.conn.execute("DELETE FROM llm_calls WHERE ts < ?", (before_ts,))
                self.conn.execute("DELETE FROM anchors WHERE departed_at < ?", (before_ts,))
            self.conn.commit()

    def stats(self):
        row = self.query_one(
            "SELECT COUNT(*) AS n, MIN(ts) AS t0, MAX(ts) AS t1 FROM events"
        )
        return {
            "events": row["n"] if row else 0,
            "first_ts": row["t0"] if row else None,
            "last_ts": row["t1"] if row else None,
        }


_DB = None


def get_db():
    """全局数据库单例。"""
    global _DB
    if _DB is None:
        _DB = Database()
    return _DB
