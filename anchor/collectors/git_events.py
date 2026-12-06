"""Git 事件采集：commit、diff 摘要、仓库归属。

只用标准库调用 git 命令行，避免依赖 gitpython。
所有调用都有超时保护，失败静默降级。
"""

from __future__ import print_function

import os
import subprocess
import threading
import time


def _run_git(args, cwd, timeout=5):
    try:
        result = subprocess.run(
            ["git"] + list(args),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        return result.stdout.decode("utf-8", errors="replace")
    except Exception:
        return None


def find_repo_root(path):
    """向上查找 .git 目录。"""
    if not path:
        return None
    current = os.path.abspath(path)
    if os.path.isfile(current):
        current = os.path.dirname(current)
    while True:
        if os.path.isdir(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


class GitWatcher(object):
    """轮询各仓库的 HEAD 与工作区状态，产出 git_commit / git_diff 事件。"""

    def __init__(self, repo_paths, on_change, poll_interval=15.0):
        self.repo_paths = [p for p in (repo_paths or []) if p and os.path.isdir(p)]
        self.on_change = on_change
        self.poll_interval = poll_interval
        self._last_head = {}
        # 用 Event 而不是 bool：轮询线程要用 wait() 做可中断休眠，
        # 用 bool 会抛 AttributeError 并让整个 Git 采集线程静默死掉。
        self._stop = threading.Event()

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="anchor-git")
        self._thread.daemon = True
        self._thread.start()
        return True

    def stop(self):
        self._stop.set()

    # ------------------------------------------------------------------
    def _run(self):
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception as exc:  # pragma: no cover
                print("[anchor] Git 轮询异常: %s" % exc)
            self._stop.wait(self.poll_interval)

    def poll(self):
        """检查一次所有仓库，产出事件。"""
        for repo in self.repo_paths:
            head = _run_git(["rev-parse", "HEAD"], repo)
            if head is None:
                continue
            head = head.strip()
            previous = self._last_head.get(repo)
            if previous and previous != head:
                subject = _run_git(["log", "-1", "--pretty=%s"], repo) or ""
                try:
                    self.on_change({
                        "kind": "git_commit",
                        "repo": repo,
                        "ts": time.time(),
                        "payload": {
                            "commit": head[:12],
                            "subject": subject.strip(),
                            "files": self._changed_files(repo, head),
                        },
                    })
                except Exception:
                    pass
            self._last_head[repo] = head

            # 未提交变更（仅在有变化时记一条，作为「产出」的轻量证据）
            status = _run_git(["status", "--porcelain"], repo)
            if status and status.strip():
                files = [line[3:].strip() for line in status.strip().splitlines() if len(line) > 3]
                try:
                    self.on_change({
                        "kind": "git_diff",
                        "repo": repo,
                        "ts": time.time(),
                        "payload": {
                            "changed_files": files[:20],
                            "count": len(files),
                        },
                    })
                except Exception:
                    pass

    @staticmethod
    def _changed_files(repo, head):
        output = _run_git(["show", "--name-only", "--pretty=format:", head], repo)
        if not output:
            return []
        return [line.strip() for line in output.strip().splitlines() if line.strip()][:30]


class GitDiffSnapshot(object):
    """按需生成某个仓库的 diff 摘要（供封存时使用，不常驻轮询）。"""

    def __init__(self, repo):
        self.repo = repo

    def summary(self, max_files=8, max_chars_per_file=600):
        """返回 {path: diff文本片段} 的字典。"""
        if not self.repo or not os.path.isdir(self.repo):
            return {}
        output = _run_git(["diff"], self.repo, timeout=10)
        if not output or not output.strip():
            return {}

        chunks = {}
        current = None
        buffer = []
        for line in output.splitlines():
            if line.startswith("diff --git"):
                if current and buffer:
                    chunks[current] = "\n".join(buffer)[:max_chars_per_file]
                current = _path_from_diff_header(line)
                buffer = []
            elif current:
                buffer.append(line)
        if current and buffer:
            chunks[current] = "\n".join(buffer)[:max_chars_per_file]
        return dict(list(chunks.items())[:max_files])

    def untracked(self):
        output = _run_git(["ls-files", "--others", "--exclude-standard"], self.repo)
        if not output:
            return []
        return [line.strip() for line in output.strip().splitlines() if line.strip()]


def _path_from_diff_header(header):
    """从 'diff --git a/x b/x' 解析出目标路径。"""
    parts = header.split()
    if len(parts) >= 4:
        target = parts[3]
        if target.startswith("b/"):
            target = target[2:]
        return target
    return ""
