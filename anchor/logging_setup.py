"""日志轮转 + 单实例锁：让 daemon 能作为开机自启常驻进程安全运行。

**为什么需要这两个东西**

1. **日志轮转** —— daemon 是长驻进程，`print` 到 stdout 会无限增长。
   开机自启场景下没人会手动清日志，所以必须自动轮转 + 自动清理旧文件。
   轮转按**天**切分（研究数据按天分析，日志对齐日期更好查），
   同时保留 N 天，超期自动删除。

2. **单实例锁** —— 开机自启 + 手动启动可能撞车。
   两个进程同时写同一个 SQLite 会导致锁冲突，
   也会让「切换次数」「episode 切分」等指标被重复计数 —— 这对实验是致命的。
   所以用文件锁保证同一时间只有一个 daemon。

**Windows 注意**：计划任务里「不管用户是否登录都要运行」会进入 Session 0，
此时没有交互式桌面，`GetForegroundWindow()` 返回 0，窗口标题采集会退化。
所以自启任务配置为**仅在用户登录时运行**（详见安装脚本）。
"""

from __future__ import print_function

import os
import sys
import time


# --------------------------------------------------------------------------
# 日志轮转
# --------------------------------------------------------------------------
class RotatingLogger(object):
    """把 stdout/stderr 重定向到按天切分的日志文件，并自动清理旧日志。

    用法：
        logger = RotatingLogger(log_dir, keep_days=14)
        logger.start()          # 重定向 stdout/stderr
        ...
        logger.stop()           # 还原
    """

    def __init__(self, log_dir, keep_days=14, prefix="anchor"):
        self.log_dir = log_dir
        self.keep_days = int(keep_days)
        self.prefix = prefix
        self._original_stdout = None
        self._original_stderr = None
        self._handle = None
        self._current_day = None
        self._path = None

    # ------------------------------------------------------------------
    def start(self):
        """开始重定向输出。"""
        if self._handle is not None:
            return self._path
        if not os.path.isdir(self.log_dir):
            os.makedirs(self.log_dir)
        self._original_stdout = _StreamProxy(self, "stdout")
        self._original_stderr = _StreamProxy(self, "stderr")
        sys.stdout = self._original_stdout
        sys.stderr = self._original_stderr
        # 立即建好当天文件，让调用方能拿到路径（并触发一次过期清理）
        self._ensure_handle()
        return self._path

    def stop(self):
        """还原 stdout/stderr 并关闭文件句柄。"""
        if self._original_stdout is not None:
            sys.stdout = self._original_stdout._real
            sys.stderr = self._original_stderr._real
        self._close_handle()
        self._original_stdout = None
        self._original_stderr = None

    # ------------------------------------------------------------------
    def write(self, text, stream="out"):
        """写一行日志（自动处理轮转与错误）。"""
        try:
            self._ensure_handle()
            if self._handle is None:
                return
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            self._handle.write("[%s] %s\n" % (stamp, text.rstrip("\n")))
            self._handle.flush()
        except Exception:
            pass    # 日志失败绝不能影响采集主链路

    def _ensure_handle(self):
        today = time.strftime("%Y-%m-%d")
        if self._handle is not None and self._current_day == today:
            return
        self._close_handle()
        self._current_day = today
        self._path = os.path.join(self.log_dir,
                                  "%s_%s.log" % (self.prefix, today))
        try:
            self._handle = open(self._path, "a", encoding="utf-8")
        except Exception:
            self._handle = None
            return
        self._write_header()
        self.cleanup()
    def _close_handle(self):
        if self._handle is not None:
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None

    def _write_header(self):
        try:
            self._handle.write(
                "\n===== Anchor 日志开始 %s =====\n"
                % time.strftime("%Y-%m-%d %H:%M:%S"))
        except Exception:
            pass

    # ------------------------------------------------------------------
    def cleanup(self):
        """删除超过保留期的日志文件。返回删除的文件数。"""
        if self.keep_days <= 0 or not os.path.isdir(self.log_dir):
            return 0
        cutoff = time.time() - self.keep_days * 86400
        removed = 0
        try:
            for name in os.listdir(self.log_dir):
                if not name.startswith(self.prefix + "_") or not name.endswith(".log"):
                    continue
                path = os.path.join(self.log_dir, name)
                try:
                    if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                        os.remove(path)
                        removed += 1
                except Exception:
                    pass
        except Exception:
            pass
        return removed


class _StreamProxy(object):
    """代理 stdout/stderr，把写入转到 RotatingLogger。

    同时保留原始流 —— 异常栈等不该丢的东西仍会进控制台
    （尤其是计划任务启动初期，调试很有用）。
    """

    def __init__(self, logger, kind):
        self._logger = logger
        self._kind = kind
        self._real = getattr(sys, kind)
    def write(self, text):
        if text and not text.isspace():
            self._logger.write(text, self._kind)
        try:
            self._real.write(text)
        except Exception:
            pass

    def flush(self):
        try:
            self._real.flush()
        except Exception:
            pass

    def isatty(self):
        try:
            return self._real.isatty()
        except Exception:
            return False

    def __getattr__(self, name):
        return getattr(self._real, name)


# --------------------------------------------------------------------------
# 单实例锁
# --------------------------------------------------------------------------
class SingleInstanceLock(object):
    """基于文件锁的单实例守卫（Windows 用 msvcrt，POSIX 用 fcntl）。

    为什么要这个：两个 daemon 同时跑会
    - 争抢 SQLite 写锁
    - **重复计数**切换次数与 episode（对 TRL 实验是致命的）
    - 重复封存、重复弹提示（用户会直接弃用）
    """

    def __init__(self, path):
        self.path = path
        self._handle = None

    def acquire(self):
        """拿到锁返回 True；已被别人占用返回 False。"""
        parent = os.path.dirname(self.path)
        if parent and not os.path.isdir(parent):
            try:
                os.makedirs(parent)
            except OSError:
                pass
        try:
            self._handle = open(self.path, "a+")
        except Exception:
            # 拿不到锁文件就放行 —— 总比让采集起不来强
            return True
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._handle.seek(0)
            self._handle.truncate()
            self._handle.write("%d\n" % os.getpid())
            self._handle.flush()
            return True
        except Exception:
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None
            return False

    def release(self):
        if self._handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            self._handle.close()
        except Exception:
            pass
        self._handle = None

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("已有另一个 Anchor 守护进程在运行")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.release()
        return False
