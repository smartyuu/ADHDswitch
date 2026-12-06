"""ScopeResolver 测试：任务身份的稳定性与亲和度判断。

核心断言：**同一个项目的不同文件 → 同一个身份**。
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.pipeline.scope import (  # noqa: E402
    AffinityJudge, ScopeResolver, _parse_verdict, _segments,
    _strip_app_suffix,
)


class TestScopeResolver(unittest.TestCase):
    def setUp(self):
        self.cfg = {"scope": {"enabled": True, "max_title_segment": 48}}
        self.resolver = ScopeResolver(self.cfg)

    def test_same_project_different_files_same_scope(self):
        """核心断言：切 20 个文件 = 1 个任务。"""
        self.resolver.observe_file("E:/work/proj/metrics/trl.py",
                                   "E:/work/proj", "code")
        titles = [
            "trl.py - proj - Visual Studio Code",
            "metrics.py - proj - Visual Studio Code",
            "compress.py - proj - Visual Studio Code",
            "proj - Visual Studio Code",
        ]
        scopes = set(self.resolver.resolve("code", t) for t in titles)
        self.assertEqual(len(scopes), 1, "应只有一个身份，实际: %s" % scopes)
        self.assertIn("proj", list(scopes)[0])

    def test_learns_from_file_event(self):
        """没学到之前给降级身份，学到之后升级为 repo:xxx。"""
        before = self.resolver.resolve("code", "a.py - proj - VS Code")
        self.assertTrue(before)          # 降级但可用
        self.resolver.observe_file("E:/work/proj/a.py", "E:/work/proj", "code")
        self.assertEqual(self.resolver.resolve("code", "a.py - proj - VS Code"),
                         "repo:proj")

    def test_browser_resolves_to_host(self):
        self.assertEqual(self.resolver.resolve("chrome", "Stack Overflow",
                                               url="https://stackoverflow.com/q/1"),
                         "web:stackoverflow.com")

    def test_different_repos_different_scopes(self):
        self.resolver.observe_file("E:/work/alpha/a.py", "E:/work/alpha", "code")
        self.resolver.observe_file("E:/work/beta/b.py", "E:/work/beta", "code")
        scope_a = self.resolver.resolve("code", "a.py - alpha - VS Code")
        scope_b = self.resolver.resolve("code", "b.py - beta - VS Code")
        self.assertNotEqual(scope_a, scope_b)

    def test_affinity_same_repo(self):
        self.resolver.observe_file("E:/work/proj/a.py", "E:/work/proj", "code")
        scope = self.resolver.resolve("code", "a.py - proj - VS Code")
        self.assertEqual(self.resolver.affinity(scope, scope), "same")

    def test_affinity_same_name_different_prefix(self):
        """code:proj 与 repo:proj 是同一个任务。"""
        self.assertEqual(
            self.resolver.affinity("code:proj", "repo:proj"), "same")

    def test_affinity_repo_and_web_is_related(self):
        """看文档是同一任务的延续 → related（值得问 LLM）。"""
        self.assertEqual(
            self.resolver.affinity("repo:proj", "web:stackoverflow.com"),
            "related")

    def test_affinity_different_repos_is_different(self):
        self.assertEqual(
            self.resolver.affinity("repo:alpha", "repo:beta"), "different")

    def test_fallback_when_nothing_learned(self):
        """没学到任何映射 → 也能给出一个身份（实验不中断）。"""
        scope = self.resolver.resolve("code", "main.py - VS Code")
        self.assertTrue(scope)
        self.assertTrue(scope.startswith("code:"))

    def test_title_parsing(self):
        segments = _segments("trl.py - proj - Visual Studio Code")
        self.assertEqual(len(segments), 3)
        stripped = _strip_app_suffix(segments, "code")
        self.assertNotIn("Visual Studio Code", stripped)

    def test_app_suffix_stripped_without_alias_table(self):
        """不在别名表里的 app 也必须剥离 app 名段。

        这是「不靠穷举名单」的核心保证：
        cursor / figma / slack 等新工具都要能正确识别项目段。
        """
        for app, title, expected in (
                ("cursor", "a.py - projA - Cursor", "proja"),
                ("figma", "会员改版 - Figma", "会员改版"),
                ("myeditor", "b.py - projB - MyEditor", "projb"),
                ("someide", "c.py - projC - SomeIDE", "projc"),
        ):
            scope = self.resolver.resolve(app, title)
            self.assertTrue(scope.endswith(expected),
                            "%s / %s → %s，期望以 %s 结尾"
                            % (app, title, scope, expected))

    def test_different_projects_same_app_dont_collapse(self):
        """同一个 app 里的不同项目不能坍缩成同一个身份。

        这比切窗碎片化更严重：坍缩会让 TRL 完全失真。
        """
        scope_a = self.resolver.resolve("cursor", "a.py - projA - Cursor")
        scope_b = self.resolver.resolve("cursor", "b.py - projB - Cursor")
        self.assertNotEqual(scope_a, scope_b)
        self.assertEqual(self.resolver.affinity(scope_a, scope_b), "different")

    def test_registered_project_wins(self):
        """登记的项目目录 → 身份绝对稳定。"""
        cfg = {"scope": {"enabled": True,
                         "projects": [{"path": "E:/work/proj",
                                       "name": "proj"}]}}
        resolver = ScopeResolver(cfg)
        self.assertEqual(resolver.projects[0]["scope"], "repo:proj")
        # 文件在项目内
        self.assertEqual(
            resolver.observe_file("E:/work/proj/a/b.py", "E:/work/proj", "code"),
            "repo:proj")
        # 标题匹配项目名
        self.assertEqual(
            resolver.resolve("code", "x.py - proj - Visual Studio Code"),
            "repo:proj")

    def test_registered_project_does_not_swallow_others(self):
        """登记一个项目后，其它项目仍要有独立身份。"""
        cfg = {"scope": {"enabled": True,
                         "projects": [{"path": "E:/work/proj",
                                       "name": "proj"}]}}
        resolver = ScopeResolver(cfg)
        scope = resolver.resolve("code", "x.py - otherproj - Visual Studio Code")
        self.assertNotEqual(scope, "repo:proj")
        self.assertIn("otherproj", scope)

    def test_filename_title_uses_app_repo_mapping(self):
        """标题只有文件名时，才用「这个 app 最近在哪个仓库」。"""
        self.resolver.observe_file("E:/work/projX/a.py", "E:/work/projX", "code")
        self.assertEqual(self.resolver.resolve("code", "a.py - Code"),
                         "repo:projx")

    # ------------------------------------------------------------------
    # 回归测试：登记项目后文件归属必须正确
    # ------------------------------------------------------------------
    def _resolver_with_projects(self):
        cfg = {"scope": {"enabled": True, "projects": [
            {"path": "E:/work/alpha", "name": "alpha"},
            {"path": "E:/work/beta", "name": "beta"},
            {"path": "E:/work/gammaproj", "name": "gamma"},
        ]}}
        return ScopeResolver(cfg)

    def test_registered_project_file_ownership(self):
        """文件事件必须归到它自己所在的项目。

        回归缺陷：resolve() 的文件分支先走 resolve_repo_for_path，
        而后者有一个「同盘符最近的已学习仓库」回退，
        于是所有文件都被归到同一个项目 → TRL 完全失真。
        """
        resolver = self._resolver_with_projects()
        cases = [
            ("E:/work/alpha/a.py", "repo:alpha"),
            ("E:/work/beta/b.py", "repo:beta"),
            ("E:/work/gammaproj/c.py", "repo:gamma"),
        ]
        for path, expected in cases:
            resolver.observe_file(path, None, "file")
            self.assertEqual(resolver.resolve("file", None, None, path),
                             expected, "路径 %s 归属错误" % path)

    def test_registered_project_ownership_stable_across_files(self):
        """连续观察多个项目后再解析，归属仍须正确。"""
        resolver = self._resolver_with_projects()
        for path, _ in [("E:/work/alpha/a.py", ""), ("E:/work/beta/b.py", ""),
                        ("E:/work/gammaproj/c.py", "")]:
            resolver.observe_file(path, None, "file")
        for path, expected in [("E:/work/alpha/a.py", "repo:alpha"),
                               ("E:/work/beta/b.py", "repo:beta"),
                               ("E:/work/gammaproj/c.py", "repo:gamma")]:
            self.assertEqual(resolver.resolve("file", None, None, path),
                             expected)

    def test_file_outside_projects_not_assigned_to_arbitrary_project(self):
        """项目外的文件不得被归到某个项目（会凭空制造归属）。"""
        resolver = self._resolver_with_projects()
        resolver.observe_file("E:/work/alpha/a.py", None, "file")
        key = resolver.resolve("file", None, None, "E:/Downloads/random.pdf")
        self.assertNotIn("alpha", key)
        self.assertNotIn("beta", key)
        self.assertNotIn("gamma", key)


class TestAffinityJudge(unittest.TestCase):
    def test_parse_verdict_json(self):
        self.assertEqual(
            _parse_verdict('{"verdict": "continue", "reason": "x"}'), "continue")
        self.assertEqual(
            _parse_verdict('{"verdict": "new"}'), "new")

    def test_parse_verdict_garbage(self):
        self.assertEqual(_parse_verdict("完全无关"), "unknown")
        self.assertEqual(_parse_verdict(""), "unknown")

    def test_disabled_returns_unknown(self):
        """LLM 关闭时返回 unknown → 调用方退回规则判断。"""
        judge = AffinityJudge(cfg={"scope": {"affinity_llm_mode": "none"}})
        self.assertFalse(judge.enabled)
        self.assertEqual(judge.judge("repo:a", "web:b", ["x"], ["y"]), "unknown")


class TestSwitchingResilience(unittest.TestCase):
    """程序员高频切窗 → 不应该产生碎片 episode。"""

    def setUp(self):
        from anchor.config import get_config
        from anchor.pipeline.episode import EpisodeTracker
        from anchor.storage.db import Database

        self.tmpdir = tempfile.mkdtemp(prefix="anchor_switch_")
        self.cfg = get_config()
        self.db = Database(os.path.join(self.tmpdir, "s.db"))
        self.tracker = EpisodeTracker(self.cfg, self.db)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_frequent_switching_yields_few_episodes(self):
        from anchor.pipeline.schema import FILE_CHANGE, FOCUS_CHANGE, make_event

        base = time.time() - 3600
        ts = base
        closed = []
        files = ["a.py", "b.py", "c.py", "d.py"]
        index = 0
        while ts < base + 1800:
            phase = index % 3
            if phase == 0:
                event = make_event(
                    FOCUS_CHANGE, ts, app="code",
                    window_title="%s - proj - Visual Studio Code"
                                 % files[index % len(files)])
            elif phase == 1:
                event = make_event(FOCUS_CHANGE, ts, app="chrome",
                                   window_title="Stack Overflow")
            else:
                event = make_event(FOCUS_CHANGE, ts, app="slack",
                                   window_title="#proj - Slack")
            self.db.insert_event(event)
            self.tracker.observe(event)
            if index % 4 == 0:
                self.tracker.observe(make_event(
                    FILE_CHANGE, ts + 1, app="file",
                    path="E:/work/proj/a.py", repo="E:/work/proj"))
            result = self.tracker.observe(event)
            if result:
                closed.append(result)
            ts += 45
            index += 1
        final = self.tracker.flush()
        if final:
            closed.append(final)

        self.assertLessEqual(len(closed), 3,
                             "30 分钟切 40 次应只产生极少 episode，实际 %d"
                             % len(closed))

    def test_min_episode_discards_fragments(self):
        from anchor.pipeline.schema import FOCUS_CHANGE, make_event

        base = time.time() - 3600
        # 切走 30 秒又切回来 → 碎片，应被丢弃
        self.tracker.observe(make_event(
            FOCUS_CHANGE, base, app="code", window_title="a.py - proj - VS Code"))
        closed = self.tracker.observe(make_event(
            FOCUS_CHANGE, base + 30, app="chrome", window_title="x"))
        self.assertIsNone(closed, "短碎片应被丢弃")


if __name__ == "__main__":
    unittest.main()
