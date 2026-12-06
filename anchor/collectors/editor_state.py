"""编辑器状态采集：最近编辑的文件与光标位置。

这是 N3「工作区重建」能定位到行号的关键。

三种实现，按可用性降级：
1. VS Code 扩展写出的 JSON 文件（最准，含 line/col）
2. IDE 本地存储（.idea / VS Code workspaceStorage）里的最近打开文件
3. 通用兜底：由文件事件推断「最近编辑的文件 + 修改时间」，行号留空

不主动注入任何按键或焦点劫持 —— 纯读取，无干扰。
"""

from __future__ import print_function

import json
import os
import time

STATE_FILE_NAMES = ("anchor_state.json", ".anchor_state.json")


class EditorStateCollector(object):
    """读取编辑器状态文件（由配套扩展或用户脚本写入）。"""

    def __init__(self, search_dirs=None):
        self.search_dirs = [d for d in (search_dirs or []) if d and os.path.isdir(d)]
        self._cache = {"ts": 0.0, "value": None}

    def read(self, max_age_sec=120.0):
        """返回 {'path':..., 'line':..., 'col':..., 'app':...} 或 None。"""
        now = time.time()
        if self._cache["value"] is not None and now - self._cache["ts"] < 5.0:
            return self._cache["value"]
        value = self._read_files()
        self._cache = {"ts": now, "value": value}
        return value

    def _read_files(self):
        for directory in self.search_dirs:
            for name in STATE_FILE_NAMES:
                full = os.path.join(directory, name)
                if not os.path.isfile(full):
                    continue
                try:
                    if time.time() - os.path.getmtime(full) > 300:
                        continue
                    with open(full, "r", encoding="utf-8") as handle:
                        data = json.load(handle)
                    if data:
                        return data
                except Exception:
                    continue
        return None


class RecentFileTracker(object):
    """由文件事件推断「最近编辑的文件」，作为编辑器状态的兜底。"""

    def __init__(self):
        self._last = None
        self._last_ts = 0.0

    def observe(self, path, ts=None):
        if not path:
            return
        self._last = path
        self._last_ts = ts or time.time()

    def current(self):
        if not self._last:
            return None
        return {"path": self._last, "line": None, "col": None, "ts": self._last_ts}

    def latest(self, within_sec=600.0):
        """仅在最近 within_sec 内有编辑才返回。"""
        now = time.time()
        if not self._last or (now - self._last_ts) > within_sec:
            return None
        return self.current()


class VsCodeExtensionBridge(object):
    """VS Code 扩展侧的写入端契约（供扩展实现参考）。

    扩展只需把当前编辑器状态写到 <workspace>/.anchor_state.json：
        {"path": "...", "line": 42, "col": 7, "app": "code", "ts": 1699999999.0}
    """

    @staticmethod
    def write_state(target_dir, path, line=None, col=None, app="code"):
        payload = {
            "path": path,
            "line": line,
            "col": col,
            "app": app,
            "ts": time.time(),
        }
        target = os.path.join(target_dir, STATE_FILE_NAMES[0])
        tmp = target + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, target)
            return True
        except Exception:
            return False


def infer_repo_and_path(path):
    """从文件路径推导 (repo_root, relative_path)。"""
    from .git_events import find_repo_root

    if not path:
        return None, None
    repo = find_repo_root(path)
    if not repo:
        return None, path
    try:
        rel = os.path.relpath(path, repo)
    except ValueError:
        rel = path
    return repo, rel
