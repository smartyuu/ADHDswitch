"""N1 封存（Seal）：从行为轨迹构造上下文包。

对应 MVP_SPEC.md §4。这一层只做**抽取与脱敏**，不调用 LLM —— LLM 在 compress.py。
把二者分开的原因：上下文包的构造是确定性的、可测试的、可离线验证的；
而 LLM 压缩是不可靠的、需要单独约束与降级。

上下文包是后续 LLM 输入的唯一来源，也是溯源校验的依据。
"""

from __future__ import print_function

import json
import os
import time

from ..collectors.editor_state import infer_repo_and_path
from ..pipeline.schema import (
    EDITOR_STATE, FILE_CHANGE, FOCUS_CHANGE, GIT_COMMIT, GIT_DIFF,
    PRODUCING_KINDS, VOICE_NOTE, WEB_VISIT,
)
from ..storage.privacy import PrivacyFilter


class ContextBuilder(object):
    """构造封存上下文包。"""

    def __init__(self, db, cfg=None, privacy=None):
        from ..config import as_config

        self.cfg = as_config(cfg)
        self.db = db
        self.privacy = privacy or PrivacyFilter(self.cfg)
        # 由调用方（daemon）在封存时传入的编辑器位置提示
        self._editor_hint = {}

    # ------------------------------------------------------------------
    def build(self, episode, window_sec=None):
        """为一个 episode 构造上下文包。

        episode: dict，含 workspace_key / started_at / ended_at / anchor_app
        返回 dict（可直接 JSON 序列化，作为 LLM 输入）
        """
        window_sec = window_sec or float(
            self.cfg.get_path("episode.seal_window_sec", 900))
        end = episode["ended_at"]
        start = max(episode["started_at"], end - window_sec)

        rows = self.db.events_between(start, end)
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload"] or "{}")
            except Exception:
                payload = {}
            events.append({
                "id": row["id"],
                "ts": row["ts"],
                "kind": row["kind"],
                "app": row["app"],
                "window_title": row["window_title"],
                "url": row["url"],
                "path": row["path"],
                "repo": row["repo"],
                "payload": payload,
                "workspace_key": row["workspace_key"],
                "sensitivity": row["sensitivity"],
            })

        # 脱敏（过滤敏感事件、剥离 token）
        # 注意：敏感事件不直接丢弃，而是记成「占位」——
        # 直接丢弃会在时间轴上留下看不见的黑洞，
        # 让「离开时长」「空闲判定」等指标把敏感时段误判成别的模式。
        kept = []
        redacted = []
        for event in events:
            if event["sensitivity"] >= 2:
                redacted.append(event["ts"])
                continue
            self.privacy.scrub_event(event)
            kept.append(event)

        pack = {
            "episode": {
                "workspace_key": episode["workspace_key"],
                "anchor_app": episode.get("anchor_app"),
                "started_at": episode["started_at"],
                "ended_at": episode["ended_at"],
                "duration_sec": round(end - episode["started_at"], 1),
                "exit_reason": episode.get("exit_reason"),
            },
            "files": self._files(kept),
            "git": self._git(kept),
            "web": self._web(kept),
            "voice_notes": self._voice(kept),
            "editor": self._editor(kept),
            "app_sequence": self._app_sequence(kept),
            "evidence_ids": [e["id"] for e in kept],
            # 敏感时段只留时间戳占位，不留任何内容。
            # 下游（CSE/空闲/中断时长）可以据此知道「这段时间有活动但不可见」，
            # 从而避免把敏感时段误算成空闲或切走。
            "redacted_span": {
                "count": len(redacted),
                "first_ts": min(redacted) if redacted else None,
                "last_ts": max(redacted) if redacted else None,
            },
        }
        # 兜底：封存窗口内没有可用文件/网页时，用窗口外的最近活动补齐，
        # 否则重建清单会是空的，「一键恢复现场」就什么也打不开。
        if not pack["files"]:
            pack["files"] = self._recent_files(episode, limit=6)
        if not pack["web"]:
            pack["web"] = self._recent_web(end, limit=5)
        if not pack["editor"] and pack["files"]:
            first = pack["files"][0]
            pack["editor"] = {"path": first["path"],
                              "line": first.get("last_line"),
                              "col": None, "app": None}
        return pack

    def _recent_files(self, episode, limit=6):
        """封存窗口外的最近修改文件（同工作区优先）。"""
        key = episode.get("workspace_key") or ""
        try:
            rows = self.db.query(
                "SELECT path, ts, workspace_key FROM events"
                " WHERE kind = ? AND path IS NOT NULL AND path != ''"
                " ORDER BY ts DESC LIMIT 120", (FILE_CHANGE,))
        except Exception:
            return []
        out, seen = [], set()
        for row in rows:
            path = row["path"]
            norm = path.replace("\\", "/").lower()
            if norm in seen or self._is_internal_path(norm):
                continue
            seen.add(norm)
            repo, rel = infer_repo_and_path(path)
            same = bool(key) and (row["workspace_key"] or "") == key
            out.append({
                "path": path, "repo": repo, "rel_path": rel,
                "basename": os.path.basename(path), "last_ts": row["ts"],
                "changes": 1, "last_line": None, "_same": same,
            })
            if len(out) >= limit * 4:
                break
        out.sort(key=lambda x: (not x.pop("_same", False), -(x["last_ts"] or 0)))
        return out[:limit]

    def _recent_web(self, end, limit=5):
        """封存窗口外的最近浏览记录。"""
        try:
            rows = self.db.query(
                "SELECT url, window_title, ts FROM events"
                " WHERE kind = ? AND url IS NOT NULL AND url != ''"
                " ORDER BY ts DESC LIMIT ?", (WEB_VISIT, limit * 3))
        except Exception:
            return []
        out, seen = [], set()
        for row in rows:
            if row["url"] in seen:
                continue
            seen.add(row["url"])
            out.append({"url": row["url"], "title": row["window_title"],
                        "ts": row["ts"]})
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _is_internal_path(norm_path):
        """Anchor 自身写入的路径（卡片库/日志/数据）不是用户工作文件。"""
        from ..config import DATA_DIR, LOG_DIR, VAULT_DIR

        for root in (VAULT_DIR, LOG_DIR, DATA_DIR):
            if norm_path.startswith(str(root).replace("\\", "/").lower()):
                return True
        return False

    # ------------------------------------------------------------------
    def _files(self, events):
        limit = int(self.cfg.get_path("seal.max_files", 10))
        by_path = {}
        for event in events:
            if event["kind"] != FILE_CHANGE:
                continue
            path = event.get("path")
            if not path:
                continue
            # Anchor 自己写卡片库/日志的事件不是用户的工作文件
            if self._is_internal_path(path.replace("\\", "/").lower()):
                continue
            entry = by_path.setdefault(path, {
                "path": path,
                "changes": 0,
                "last_ts": 0.0,
                "kind": event["kind"],
            })
            entry["changes"] += 1
            entry["last_ts"] = max(entry["last_ts"], event["ts"])
            payload = event.get("payload") or {}
            if payload.get("line") is not None:
                entry["last_line"] = payload.get("line")
            if payload.get("change"):
                entry["change"] = payload["change"]
        ordered = sorted(by_path.values(), key=lambda x: x["last_ts"], reverse=True)
        for entry in ordered:
            repo, rel = infer_repo_and_path(entry["path"])
            entry["repo"] = repo
            entry["rel_path"] = rel
            entry["basename"] = os.path.basename(entry["path"])
            entry["last_ts"] = round(entry["last_ts"], 1)
        return ordered[:limit]

    def _git(self, events):
        commits, diffs = [], []
        for event in events:
            if event["kind"] == GIT_COMMIT:
                payload = event.get("payload") or {}
                commits.append({
                    "commit": payload.get("commit"),
                    "subject": payload.get("subject"),
                    "files": (payload.get("files") or [])[:8],
                    "ts": round(event["ts"], 1),
                })
            elif event["kind"] == GIT_DIFF:
                payload = event.get("payload") or {}
                diffs.append({
                    "repo": event.get("repo"),
                    "changed_files": (payload.get("changed_files") or [])[:8],
                    "count": payload.get("count"),
                    "ts": round(event["ts"], 1),
                })
        if not commits and not diffs:
            return {}
        return {
            "repo": (diffs[-1]["repo"] if diffs else None),
            "commits": commits[-3:],
            "uncommitted": diffs[-1] if diffs else None,
        }

    def _web(self, events):
        limit = int(self.cfg.get_path("seal.max_urls", 8))
        seen = []
        for event in events:
            if event["kind"] != WEB_VISIT:
                continue
            url = event.get("url")
            if not url:
                continue
            seen.append({
                "url": url,
                "title": event.get("window_title"),
                "ts": round(event["ts"], 1),
            })
        # 去重（按 URL），保留最新
        deduped = {}
        for item in seen:
            deduped[item["url"]] = item
        ordered = sorted(deduped.values(), key=lambda x: x["ts"], reverse=True)
        return ordered[:limit]

    def _voice(self, events):
        limit = int(self.cfg.get_path("seal.max_voice_notes", 2))
        notes = []
        for event in events:
            if event["kind"] != VOICE_NOTE:
                continue
            payload = event.get("payload") or {}
            notes.append({
                "text": payload.get("text"),
                "ts": round(event["ts"], 1),
            })
        return notes[-limit:]

    def _editor(self, events):
        for event in reversed(events):
            if event["kind"] != EDITOR_STATE:
                continue
            payload = event.get("payload") or {}
            return {
                "path": payload.get("path"),
                "line": payload.get("line"),
                "col": payload.get("col"),
                "app": payload.get("app"),
            }
        # 标题解析出的位置（daemon 在封存时传入）
        hint = (self._editor_hint or {})
        if hint.get("path"):
            return {"path": hint["path"], "line": hint.get("line"),
                    "col": hint.get("col"), "app": hint.get("app")}
        # 兜底：用最近编辑的文件
        for entry in self._files(events):
            return {
                "path": entry["path"],
                "line": entry.get("last_line"),
                "col": None,
                "app": None,
            }
        return {}

    def _app_sequence(self, events):
        """应用切换序列（带时长），用于刻画「多线程跳跃」。"""
        sequence = []
        for event in events:
            if event["kind"] not in (FOCUS_CHANGE, WEB_VISIT):
                continue
            app = event.get("app") or "unknown"
            if not sequence or sequence[-1]["app"] != app:
                sequence.append({"app": app, "title": event.get("window_title"),
                                 "ts": round(event["ts"], 1)})
        return sequence[:30]


def build_restore_manifest(pack):
    """从上下文包生成 N3 重建清单。"""
    files = []
    for entry in pack.get("files", []):
        files.append({
            "path": entry["path"],
            "line": entry.get("last_line"),
            "basename": entry.get("basename"),
        })
    editor = pack.get("editor") or {}
    if editor.get("path") and not any(f["path"] == editor["path"] for f in files):
        files.insert(0, {
            "path": editor["path"],
            "line": editor.get("line"),
            "basename": os.path.basename(editor["path"]),
        })
    urls = [item["url"] for item in pack.get("web", []) if item.get("url")]
    dirs = []
    seen_dirs = set()
    for entry in pack.get("files", []):
        repo = entry.get("repo")
        if repo and repo not in seen_dirs:
            seen_dirs.add(repo)
            dirs.append(repo)
    return {
        "files": files[:6],
        "urls": urls[:5],
        "dirs": dirs[:3],
        "focus": {
            "path": editor.get("path"),
            "line": editor.get("line"),
        },
    }
