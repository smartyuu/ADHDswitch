"""文件系统事件监听：产出事件的主要来源。

TRL 的硬终点是「首个产出事件」，文件写入/保存是最可靠、最客观的代理。
用 watchdog 监听；不可用时降级为周期性目录快照轮询。
"""

from __future__ import print_function

import os
import time

try:
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    WATCHDOG_AVAILABLE = True
except Exception:  # pragma: no cover
    Observer = None
    FileSystemEventHandler = object
    WATCHDOG_AVAILABLE = False


def is_watchdog_available():
    return WATCHDOG_AVAILABLE


class _Handler(FileSystemEventHandler):
    def __init__(self, on_change, extensions, ignored_dirs):
        self.on_change = on_change
        self.extensions = set(e.lower() for e in (extensions or []))
        self.ignored = set(d.lower() for d in (ignored_dirs or []))

    def _should_report(self, path):
        parts = [p.lower() for p in os.path.normpath(path).split(os.sep)]
        if any(p in self.ignored for p in parts):
            return False
        if not self.extensions:
            return True
        return os.path.splitext(path)[1].lower() in self.extensions

    def _emit(self, kind, path):
        if not self._should_report(path):
            return
        try:
            self.on_change({
                "kind": kind,
                "path": os.path.abspath(path),
                "ts": time.time(),
            })
        except Exception as exc:  # pragma: no cover
            print("[anchor] 文件事件回调异常: %s" % exc)

    def on_any_event(self, event):
        if event.is_directory:
            return
        kind = "modified"
        if getattr(event, "event_type", "") == "created":
            kind = "created"
        elif getattr(event, "event_type", "") == "moved":
            kind = "moved"
        elif getattr(event, "event_type", "") == "deleted":
            kind = "deleted"
        self._emit(kind, getattr(event, "src_path", ""))


class FileWatcher(object):
    """监听若干目录的文件变化。"""

    def __init__(self, paths, on_change, extensions=None, ignored_dirs=None):
        self.paths = [p for p in (paths or []) if p and os.path.isdir(p)]
        self.on_change = on_change
        self.extensions = extensions or []
        self.ignored_dirs = ignored_dirs or []
        self._observer = None

    def start(self):
        if not WATCHDOG_AVAILABLE or not self.paths:
            return False
        handler = _Handler(self.on_change, self.extensions, self.ignored_dirs)
        self._observer = Observer()
        for path in self.paths:
            try:
                self._observer.schedule(handler, path, recursive=True)
            except Exception as exc:
                print("[anchor] 监听目录失败 %s: %s" % (path, exc))
        self._observer.start()
        return True

    def stop(self):
        if self._observer:
            try:
                self._observer.stop()
                self._observer.join(timeout=2.0)
            except Exception:
                pass
            self._observer = None


class SnapshotWatcher(object):
    """watchdog 不可用时的降级方案：周期性比对目录 mtime。

    精度低于事件钩子（只保证「某个时间窗内该文件被改过」），
    对 TRL 来说仍可用，因为 TRL 的终点只需要「某个产出事件发生在何时之后」。
    """

    def __init__(self, paths, on_change, extensions=None, ignored_dirs=None, interval=10.0):
        self.paths = [p for p in (paths or []) if p and os.path.isdir(p)]
        self.on_change = on_change
        self.extensions = set(e.lower() for e in (extensions or []))
        self.ignored = set(d.lower() for d in (ignored_dirs or []))
        self.interval = interval
        self._seen = {}
        self._stop = False

    def _scan(self):
        found = {}
        for root in self.paths:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if d.lower() not in self.ignored]
                for name in filenames:
                    if self.extensions and os.path.splitext(name)[1].lower() not in self.extensions:
                        continue
                    full = os.path.join(dirpath, name)
                    try:
                        found[full] = os.path.getmtime(full)
                    except OSError:
                        continue
        return found

    def start(self):
        import threading

        self._seen = self._scan()
        self._thread = threading.Thread(target=self._run, name="anchor-fs-snap")
        self._thread.daemon = True
        self._thread.start()
        return True

    def stop(self):
        self._stop = True

    def _run(self):
        import threading

        while not self._stop:
            time.sleep(self.interval)
            try:
                current = self._scan()
                for path, mtime in current.items():
                    if path not in self._seen or self._seen[path] != mtime:
                        try:
                            self.on_change({
                                "kind": "modified",
                                "path": path,
                                "ts": time.time(),
                            })
                        except Exception:
                            pass
                self._seen = current
            except Exception as exc:  # pragma: no cover
                print("[anchor] 快照轮询异常: %s" % exc)
