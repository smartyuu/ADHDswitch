"""常驻运行相关模块的测试：日志轮转、单实例锁、跨天账本结算。

这些是「开机自启」这条链路的可靠性基础：
- 单实例锁失效 → 两个 daemon 并发 → 切换次数与 episode 重复计数 → TRL 数据作废
- 日志不轮转 → 磁盘被撑满 → 采集中断
- 跨天不结算 → vault/daily 空着 → RQ4 的 H4b 拿不到数据
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.logging_setup import (  # noqa: E402
    RotatingLogger, SingleInstanceLock,
)


class TestSingleInstanceLock(unittest.TestCase):
    """单实例锁：保证同一时间只有一个 daemon。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="anchor_lock_")
        self.path = os.path.join(self.tmp, "sub", "anchor.lock")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_first_instance_acquires(self):
        lock = SingleInstanceLock(self.path)
        self.assertTrue(lock.acquire())
        lock.release()

    def test_second_instance_blocked(self):
        """第二个实例必须拿不到锁 —— 这是防重复计数的关键。"""
        first = SingleInstanceLock(self.path)
        second = SingleInstanceLock(self.path)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()

    def test_reacquire_after_release(self):
        """释放后应该能重新拿到（daemon 重启场景）。"""
        first = SingleInstanceLock(self.path)
        self.assertTrue(first.acquire())
        first.release()
        second = SingleInstanceLock(self.path)
        self.assertTrue(second.acquire())
        second.release()

    def test_context_manager_raises_on_conflict(self):
        first = SingleInstanceLock(self.path)
        first.acquire()
        try:
            with SingleInstanceLock(self.path):
                self.fail("应当抛出 RuntimeError（已有实例在运行）")
        except RuntimeError:
            pass
        finally:
            first.release()

    def test_missing_dir_is_created(self):
        """锁文件所在目录不存在时要自动创建 —— 开机自启时目录可能被清掉。"""
        self.assertFalse(os.path.isdir(os.path.dirname(self.path)))
        lock = SingleInstanceLock(self.path)
        self.assertTrue(lock.acquire())
        lock.release()


class TestRotatingLogger(unittest.TestCase):
    """日志轮转：按天切分 + 过期清理。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="anchor_log_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_creates_daily_file(self):
        logger = RotatingLogger(self.tmp, keep_days=14)
        logger.start()
        print("测试输出")
        logger.stop()
        expected = os.path.join(self.tmp,
                                "anchor_%s.log" % time.strftime("%Y-%m-%d"))
        self.assertTrue(os.path.isfile(expected))
        with open(expected, "r", encoding="utf-8") as handle:
            content = handle.read()
        self.assertIn("测试输出", content)

    def test_returns_path_immediately(self):
        logger = RotatingLogger(self.tmp, keep_days=14)
        path = logger.start()
        logger.stop()
        self.assertTrue(path)
        self.assertTrue(os.path.isfile(path))

    def test_expired_logs_removed(self):
        """超过保留期的日志必须自动删除，否则磁盘会被撑满。"""
        old = os.path.join(self.tmp, "anchor_2020-01-01.log")
        with open(old, "w", encoding="utf-8") as handle:
            handle.write("旧日志")
        ancient = time.time() - 30 * 86400
        os.utime(old, (ancient, ancient))

        logger = RotatingLogger(self.tmp, keep_days=14)
        logger.start()
        logger.stop()
        self.assertFalse(os.path.exists(old))

    def test_recent_logs_kept(self):
        """保留期内的日志不能被删。"""
        recent = os.path.join(self.tmp, "anchor_2026-12-01.log")
        with open(recent, "w", encoding="utf-8") as handle:
            handle.write("近期日志")
        logger = RotatingLogger(self.tmp, keep_days=14)
        logger.start()
        logger.stop()
        self.assertTrue(os.path.exists(recent))

    def test_unrelated_files_untouched(self):
        """只该删 anchor_*.log，其它文件不能误伤。"""
        other = os.path.join(self.tmp, "important.txt")
        with open(other, "w", encoding="utf-8") as handle:
            handle.write("别删我")
        logger = RotatingLogger(self.tmp, keep_days=14)
        logger.start()
        logger.stop()
        self.assertTrue(os.path.exists(other))

    def test_stop_restores_streams(self):
        """stop() 必须还原 stdout/stderr，否则后续输出全丢。"""
        import sys as _sys

        original_out = _sys.stdout
        logger = RotatingLogger(self.tmp, keep_days=14)
        logger.start()
        self.assertIsNot(_sys.stdout, original_out)
        logger.stop()
        self.assertIs(_sys.stdout, original_out)


class TestWatchPathMerge(unittest.TestCase):
    """监听目录合并：默认 ∪ scope.projects ∪ 命令行指定。

    覆盖会让跨项目切换采不到文件产出 → 对应 episode 不封存 → TRL 算不出。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="anchor_watch_")
        self.project = os.path.join(self.tmp, "project_a")
        os.makedirs(self.project)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _daemon(self, extra=None, projects=None):
        from anchor.config import as_config
        from anchor.daemon import AnchorDaemon

        cfg = as_config({"scope": {"projects": projects or []}})
        daemon = AnchorDaemon.__new__(AnchorDaemon)
        daemon.cfg = cfg
        daemon.watch_paths = None
        return daemon

    def test_extra_paths_are_merged_not_replacing(self):
        """命令行 --watch 是「额外」，不能顶掉默认列表。"""
        from anchor.config import as_config
        from anchor.daemon import AnchorDaemon

        cfg = as_config({"scope": {"projects": []}})
        daemon = AnchorDaemon.__new__(AnchorDaemon)
        daemon.cfg = cfg
        merged = daemon._resolve_watch_paths([self.project])
        self.assertIn(os.path.abspath(self.project), merged)
        # 默认路径（Documents/Desktop 等）也要在
        self.assertGreater(len(merged), 1)

    def test_scope_projects_included(self):
        """scope 登记的项目必须进入监听范围 —— 它们是跨任务切换的主体。"""
        from anchor.config import as_config
        from anchor.daemon import AnchorDaemon

        cfg = as_config({"scope": {"projects": [
            {"path": self.project, "name": "project_a"}]}})
        daemon = AnchorDaemon.__new__(AnchorDaemon)
        daemon.cfg = cfg
        merged = daemon._resolve_watch_paths([])
        self.assertIn(os.path.abspath(self.project), merged)

    def test_duplicates_removed(self):
        from anchor.config import as_config
        from anchor.daemon import AnchorDaemon

        cfg = as_config({"scope": {"projects": [
            {"path": self.project, "name": "project_a"}]}})
        daemon = AnchorDaemon.__new__(AnchorDaemon)
        daemon.cfg = cfg
        merged = daemon._resolve_watch_paths([self.project, self.project])
        self.assertEqual(len(merged), len(set(merged)))


if __name__ == "__main__":
    unittest.main()
