"""ActivityWatch 客户端：拉取窗口与浏览活动。

ActivityWatch 提供本地 REST API（默认 http://localhost:5600）：
- GET /api/0/info                       服务信息
- GET /api/0/buckets                    所有 bucket
- GET /api/0/buckets/<name>/events     事件序列

本模块只读，不写入 aw-server（避免与 ActivityWatch 自身的数据模型冲突）。
不可用时静默降级 —— 见 MVP_SPEC.md §10。
"""

from __future__ import print_function

import json
import urllib.error
import urllib.request


class ActivityWatchClient(object):
    """极简 AW REST 客户端（仅用标准库，避免额外依赖）。"""

    def __init__(self, url="http://localhost:5600", timeout=5.0):
        self.url = (url or "").rstrip("/")
        self.timeout = timeout
        self.available = False
        self._bucket_cache = None

    # ------------------------------------------------------------------
    def _get(self, path):
        if not self.url:
            return None
        try:
            request = urllib.request.Request(self.url + path)
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, OSError):
            return None

    def ping(self):
        info = self._get("/api/0/info")
        self.available = bool(info)
        return self.available

    # ------------------------------------------------------------------
    def buckets(self):
        if self._bucket_cache is not None:
            return self._bucket_cache
        data = self._get("/api/0/buckets")
        buckets = {}
        if isinstance(data, dict):
            for name, meta in data.items():
                buckets[name] = meta or {}
        self._bucket_cache = buckets
        return buckets

    def find_bucket(self, contains):
        """按子串匹配 bucket 名，返回 (name, type) 或 None。"""
        for name, meta in self.buckets().items():
            if contains in name:
                return name, (meta.get("type") or "")
        return None

    def events(self, bucket_name, start_ts=None, end_ts=None, limit=None):
        """拉取 bucket 的事件序列，返回 list of {id, timestamp, duration, data}。"""
        path = "/api/0/buckets/%s/events" % bucket_name
        if start_ts is not None:
            path += "?start=%s&end=%s" % (
                _iso(start_ts), _iso(end_ts if end_ts is not None else start_ts + 1)
            )
        try:
            request = urllib.request.Request(self.url + path)
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError, OSError):
            return []
        if limit and len(data) > limit:
            data = data[-limit:]
        return data

    # ------------------------------------------------------------------
    def window_events(self, start_ts=None, end_ts=None):
        """窗口事件（aw-watcher-window）。data 含 app/title。"""
        found = self.find_bucket("aw-watcher-window")
        if not found:
            return []
        out = []
        for event in self.events(found[0], start_ts, end_ts):
            data = event.get("data") or {}
            out.append({
                "ts": event.get("timestamp"),
                "duration": event.get("duration") or 0.0,
                "app": data.get("app") or "",
                "title": data.get("title") or "",
            })
        return out

    def web_events(self, start_ts=None, end_ts=None):
        """浏览事件（aw-watcher-webactivity）。data 含 title/url。"""
        found = self.find_bucket("aw-watcher-webactivity")
        if not found:
            return []
        out = []
        for event in self.events(found[0], start_ts, end_ts):
            data = event.get("data") or {}
            out.append({
                "ts": event.get("timestamp"),
                "duration": event.get("duration") or 0.0,
                "title": data.get("title") or "",
                "url": data.get("url") or "",
            })
        return out

    def activity(self, start_ts=None, end_ts=None):
        """合并窗口与浏览活动，按时间排序。

        这是 ActivityWatch 对 Anchor 的核心价值：**浏览器标签组与窗口标题**，
        这些信息 Win32 钩子拿不到。
        """
        merged = []
        for item in self.window_events(start_ts, end_ts):
            merged.append({
                "ts": item["ts"],
                "duration": item["duration"],
                "app": item["app"],
                "title": item["title"],
                "url": None,
                "source": "aw_window",
            })
        for item in self.web_events(start_ts, end_ts):
            url = item.get("url") or ""
            app = "chrome" if "chrome" in url.lower() else "browser"
            merged.append({
                "ts": item["ts"],
                "duration": item["duration"],
                "app": app,
                "title": item["title"],
                "url": item.get("url"),
                "source": "aw_web",
            })
        merged.sort(key=lambda x: (x["ts"] is None, x["ts"]))
        return merged


def _iso(ts):
    import datetime

    return datetime.datetime.utcfromtimestamp(ts).isoformat() + "Z"
