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

# 编辑器窗口标题里的「文件:行号[:列]」片段，例如
#   "flow.py:84:5 - adhdswitch - Visual Studio Code"
_TITLE_LOCATION_RE = None
_LAST_DIR = ""


def set_last_dir(directory):
    """记录最近编辑文件所在的目录，用于把标题里的文件名补成绝对路径。"""
    global _LAST_DIR
    if directory:
        _LAST_DIR = directory


def _title_regex():
    global _TITLE_LOCATION_RE
    if _TITLE_LOCATION_RE is None:
        import re

        _TITLE_LOCATION_RE = re.compile(
            r"([^\s:][^:]*?\.\w+):(\d+)(?::(\d+))?(?=\s|$)")
    return _TITLE_LOCATION_RE


def parse_title_location(title):
    """从窗口标题解析 (文件名, 行号, 列号)，解析不到返回 (None, None, None)。

    纯字符串解析，不依赖具体编辑器；VS Code / VSCodium / Cursor /
    Sublime 等都会在标题里带「文件:行号」。
    """
    if not title:
        return None, None, None
    match = _title_regex().search(title)
    if not match:
        return None, None, None
    name, line, col = match.group(1), match.group(2), match.group(3)
    # 标题里只有文件名时，拼回最近编辑文件的绝对路径
    if os.path.dirname(name) == "" and _LAST_DIR:
        name = os.path.join(_LAST_DIR, name)
    return name.strip(), int(line), int(col) if col else None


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

    def observe_title(self, title, ts=None):
        """从窗口标题补充光标位置（文件:行号）。

        这是没有扩展时的零成本兜底：不注入按键、不读编辑器内部状态，
        只解析标题里用户本来就能看到的文本。
        """
        name, line, col = parse_title_location(title)
        if not name or line is None:
            return None
        value = {"path": name, "line": line, "col": col,
                 "app": None, "ts": ts or time.time(), "source": "title"}
        self._cache = {"ts": ts or time.time(), "value": value}
        return value


class RecentFileTracker(object):
    """由文件事件推断「最近编辑的文件」，作为编辑器状态的兜底。"""

    def __init__(self):
        self._last = None
        self._last_ts = 0.0
        self._line = None
        self._col = None

    def observe(self, path, ts=None, line=None, col=None):
        if not path:
            return
        self._last = path
        self._last_ts = ts or time.time()
        set_last_dir(os.path.dirname(path))
        if line is not None:
            self._line = line
            self._col = col

    def current(self):
        if not self._last:
            return None
        return {"path": self._last, "line": self._line,
                "col": self._col, "ts": self._last_ts}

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
