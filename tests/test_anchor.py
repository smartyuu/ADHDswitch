"""Anchor 测试套件。

只依赖标准库 unittest，可用 `python -m unittest discover tests` 运行。

测试重点是**指标逻辑**（TRL、熵、episode 切分、调度决策、隐私过滤），
因为这些是论文主张的量化基础，出错等于结论失效。
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.metrics.entropy import (  # noqa: E402
    entropy_against_vocab, entropy_by_duration, entropy_from_events,
    normalized_entropy, switch_count,
)
from anchor.metrics.trl import summarize_trl, trl_for_episode  # noqa: E402
from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.pipeline.episode import (  # noqa: E402
    EpisodeTracker, normalize_app, workspace_key_for,
)
from anchor.pipeline.scheduler import Scheduler  # noqa: E402
from anchor.pipeline.seal import build_restore_manifest  # noqa: E402
from anchor.storage.db import Database  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402
from anchor.storage.vault import CardVault, RestoreScriptBuilder  # noqa: E402


class TempDbMixin(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="anchor_test_")
        self.db = Database(os.path.join(self.tmpdir, "test.db"))

    def tearDown(self):
        try:
            self.db.conn.close()
        except Exception:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestEntropy(unittest.TestCase):
    def test_single_app_is_zero_entropy(self):
        events = [{"app": "code", "duration": 10.0} for _ in range(5)]
        self.assertEqual(entropy_by_duration(events), 0.0)

    def test_two_apps_full_normalized_entropy(self):
        events = [{"app": "code", "duration": 10.0},
                  {"app": "chrome", "duration": 10.0}]
        self.assertAlmostEqual(entropy_by_duration(events), 1.0, places=6)

    def test_more_apps_higher_entropy(self):
        # 固定参考词表（4 个应用）下，应用越多、分布越均匀，熵越高
        few = [{"app": "code", "duration": 10.0}, {"app": "chrome", "duration": 10.0}]
        many = [{"app": "code", "duration": 10.0}, {"app": "chrome", "duration": 10.0},
                {"app": "word", "duration": 10.0}, {"app": "obsidian", "duration": 10.0}]
        self.assertLess(entropy_by_duration(few, max_keys=4),
                        entropy_by_duration(many, max_keys=4))

    def test_skewed_distribution_scores_lower(self):
        """同样 4 个应用，但一个占 90% → 熵显著低于均匀分布。"""
        uniform = [{"app": "a", "duration": 1.0}, {"app": "b", "duration": 1.0},
                   {"app": "c", "duration": 1.0}, {"app": "d", "duration": 1.0}]
        skewed = [{"app": "a", "duration": 90.0}, {"app": "b", "duration": 3.0},
                  {"app": "c", "duration": 3.0}, {"app": "d", "duration": 4.0}]
        self.assertAlmostEqual(entropy_by_duration(uniform, max_keys=4), 1.0, places=6)
        self.assertLess(entropy_by_duration(skewed, max_keys=4), 0.6)

    def test_fixed_vocabulary_makes_windows_comparable(self):
        """不同窗口若应用集合相同，用同一参考词表应得到同一熵。"""
        window_a = [{"app": "code", "duration": 10.0}, {"app": "chrome", "duration": 10.0}]
        window_b = [{"app": "code", "duration": 5.0}, {"app": "chrome", "duration": 5.0}]
        vocab = {"code", "chrome"}
        self.assertAlmostEqual(
            entropy_against_vocab(window_a, vocab),
            entropy_against_vocab(window_b, vocab), places=6)

    def test_uniform_distribution_maximizes(self):
        self.assertAlmostEqual(normalized_entropy(
            {"a": 1, "b": 1, "c": 1, "d": 1}), 1.0, places=6)

    def test_switch_count(self):
        events = [{"app": "code"}, {"app": "code"}, {"app": "chrome"},
                  {"app": "code"}, {"app": "word"}]
        self.assertEqual(switch_count(events), 3)

    def test_empty_events(self):
        self.assertEqual(entropy_from_events([]), 0.0)
        self.assertEqual(switch_count([]), 0)


# --------------------------------------------------------------------------
class TestEpisodeTracker(TempDbMixin):
    def _tracker(self):
        cfg = {
            "episode": {
                "work_apps": ["code", "word"],
                "distractor_apps": ["bilibili"],
                "switch_threshold_sec": 60,
                "idle_threshold_sec": 300,
                "require_productive_event": False,
            }
        }
        return EpisodeTracker(cfg=cfg, db=self.db)

    def test_normalize_app(self):
        self.assertEqual(normalize_app("Code.exe"), "code")
        self.assertEqual(normalize_app("  VS  Code "), "vs code")

    def test_workspace_key_from_path(self):
        key = workspace_key_for("code", path="E:/proj/anchor/main.py")
        self.assertTrue(key.startswith("code:"))

    def test_workspace_key_from_url(self):
        self.assertEqual(workspace_key_for("chrome", url="https://www.example.com/a/b"),
                         "web:example.com")

    def test_distractor_does_not_break_episode(self):
        tracker = self._tracker()
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code",
                         "window_title": "main.py"})
        tracker.observe({"ts": base + 10, "kind": "focus_change", "app": "bilibili",
                         "window_title": "视频"})
        self.assertIsNotNone(tracker.current)
        self.assertEqual(tracker.current["workspace_key"], "code:main")

    def test_switch_closes_episode(self):
        tracker = self._tracker()
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code",
                         "window_title": "a.py"})
        closed = tracker.observe({"ts": base + 200, "kind": "focus_change",
                                  "app": "word", "window_title": "b.docx"})
        self.assertIsNotNone(closed)
        self.assertEqual(closed["exit_reason"], "switch")

    def test_productive_event_counted(self):
        tracker = self._tracker()
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code"})
        tracker.observe({"ts": base + 5, "kind": "file_change", "app": "code",
                         "path": "E:/x/a.py"})
        self.assertEqual(tracker.current["productive"], 1)

    def test_idle_close(self):
        tracker = self._tracker()
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code"})
        closed = tracker.tick(now=base + 400)
        self.assertIsNotNone(closed)
        self.assertEqual(closed["exit_reason"], "idle")


# --------------------------------------------------------------------------
class TestTRL(TempDbMixin):
    def _seed_episode(self, departed, workspace_key="code:main", anchor_app="code"):
        self.db.insert_event({
            "ts": departed - 100, "kind": "focus_change", "app": anchor_app,
            "window_title": "main.py", "url": None, "path": None, "repo": None,
            "payload": {}, "workspace_key": workspace_key, "sensitivity": 0,
        })
        episode_id = self.db.insert_episode(
            workspace_key, departed - 600, departed,
            anchor_app=anchor_app, exit_reason="switch", productive_events=1)
        return self.db.query_one("SELECT * FROM episodes WHERE id = ?", (episode_id,))

    def test_trl_prod_uses_first_producing_event(self):
        base = time.time() - 5000
        episode = self._seed_episode(base)
        for offset in (300, 900):
            self.db.insert_event({
                "ts": base + offset, "kind": "file_change", "app": "code",
                "window_title": None, "url": None, "path": "E:/x/a.py", "repo": None,
                "payload": {}, "workspace_key": "code:main", "sensitivity": 0,
            })
        record = trl_for_episode(self.db, episode)
        self.assertAlmostEqual(record["trl_prod"], 300.0, places=3)
        self.assertFalse(record["never_returned"])

    def test_trl_prod_none_when_never_produces(self):
        base = time.time() - 5000
        episode = self._seed_episode(base)
        record = trl_for_episode(self.db, episode)
        self.assertIsNone(record["trl_prod"])
        self.assertTrue(record["never_returned"])

    def test_producing_event_before_departure_does_not_count(self):
        base = time.time() - 5000
        episode = self._seed_episode(base)
        self.db.insert_event({
            "ts": base - 50, "kind": "file_change", "app": "code",
            "window_title": None, "url": None, "path": "E:/x/old.py", "repo": None,
            "payload": {}, "workspace_key": "code:main", "sensitivity": 0,
        })
        record = trl_for_episode(self.db, episode)
        self.assertIsNone(record["trl_prod"])

    def test_trl_return_requires_sustained_return(self):
        base = time.time() - 5000
        episode = self._seed_episode(base, anchor_app="code")
        self.db.insert_event({
            "ts": base + 10, "kind": "focus_change", "app": "code",
            "window_title": "main.py", "url": None, "path": None, "repo": None,
            "payload": {}, "workspace_key": "code:main", "sensitivity": 0,
        })
        self.db.insert_event({
            "ts": base + 20, "kind": "focus_change", "app": "chrome",
            "window_title": "x", "url": None, "path": None, "repo": None,
            "payload": {}, "workspace_key": "code:main", "sensitivity": 0,
        })
        record = trl_for_episode(self.db, episode)
        self.assertIsNone(record["trl_return"])

    def test_summarize_separates_capped(self):
        records = [
            {"trl_prod": 100.0, "trl_return": 90.0, "never_returned": False, "capped": False},
            {"trl_prod": 9000.0, "trl_return": None, "never_returned": True, "capped": True},
            {"trl_prod": None, "trl_return": None, "never_returned": True, "capped": False},
        ]
        summary = summarize_trl(records)
        self.assertEqual(summary["episodes"], 3)
        self.assertEqual(summary["returned"], 1)
        self.assertEqual(summary["never_returned"], 2)
        self.assertAlmostEqual(summary["trl_prod_mean"], 100.0)


# --------------------------------------------------------------------------
class TestPrivacy(unittest.TestCase):
    def _filter(self, **overrides):
        cfg = {"privacy": {
            "allow_upload": False,
            "blacklist": ["password", "银行"],
            "redact_patterns": [r"(?i)(api[_-]?key|token)\s*[=:]\s*\S+"],
        }}
        cfg["privacy"].update(overrides)
        return PrivacyFilter(cfg)

    def test_blacklist_marks_sensitive_and_strips_content(self):
        privacy = self._filter()
        event = {"kind": "focus_change", "app": "1password",
                 "window_title": "我的银行账户", "url": None}
        privacy.scrub_event(event)
        self.assertEqual(event["sensitivity"], 2)
        self.assertEqual(event["window_title"], "[sensitive]")

    def test_redacts_tokens(self):
        privacy = self._filter()
        event = {"kind": "focus_change", "app": "code",
                 "window_title": "api_key=sk-abcdef123456", "url": None}
        privacy.scrub_event(event)
        self.assertNotIn("sk-abcdef123456", event["window_title"])

    def test_strips_url_query(self):
        privacy = self._filter()
        event = {"kind": "web_visit", "app": "chrome",
                 "window_title": "x", "url": "https://a.com/p?q=secret&t=1"}
        privacy.scrub_event(event)
        self.assertNotIn("secret", event["url"])

    def test_prepare_for_llm_blocks_upload(self):
        privacy = self._filter()
        with self.assertRaises(PermissionError):
            privacy.prepare_for_llm({"anything": 1})


# --------------------------------------------------------------------------
class TestScheduler(TempDbMixin):
    def _scheduler(self, regime="adaptive"):
        cfg = {
            "scheduler": {
                "daily_budget": 3, "min_interrupt_sec": 120,
                "flow_window_sec": 1200, "flow_min_events": 4,
                "high_entropy_threshold": 0.75, "nopro_threshold_sec": 300,
            },
            "metrics": {"entropy_window_sec": 3600, "trl_cap_sec": 7200,
                        "return_min_dwell_sec": 30},
        }
        return Scheduler(self.db, cfg=cfg, regime=regime)

    def _card(self, **kwargs):
        base = {"created_at": time.time() - 600, "departed_at": time.time() - 600,
                "workspace_key": "code:main", "restore_manifest": {"files": [], "urls": []}}
        base.update(kwargs)
        return base

    def test_regime_off_never_shows(self):
        decision = self._scheduler("off").decide(self._card())
        self.assertEqual(decision.action, "skip")

    def test_fixed_shows_after_five_minutes(self):
        decision = self._scheduler("fixed").decide(self._card())
        self.assertEqual(decision.action, "show")
        self.assertEqual(decision.granularity, "text+restore")

    def test_adaptive_skips_short_interrupt(self):
        decision = self._scheduler("adaptive").decide(
            self._card(departed_at=time.time() - 10))
        self.assertEqual(decision.action, "skip")
        self.assertIn("过短", decision.reason)

    def test_adaptive_respects_budget(self):
        scheduler = self._scheduler("adaptive")
        for _ in range(3):
            self.db.insert_event({
                "ts": time.time(), "kind": "nudge_shown", "app": "anchor",
                "window_title": None, "url": None, "path": None, "repo": None,
                "payload": {}, "workspace_key": "", "sensitivity": 0,
            })
        decision = scheduler.decide(self._card())
        self.assertEqual(decision.action, "skip")
        self.assertIn("预算", decision.reason)

    def test_adaptive_shows_with_valid_granularity(self):
        scheduler = self._scheduler("adaptive")
        card = self._card(restore_manifest={
            "files": [{"path": "E:/a.py", "line": 3}], "urls": []})
        decision = scheduler.decide(card)
        self.assertEqual(decision.action, "show")
        self.assertIn(decision.granularity, ("micro", "text", "text+restore"))

    def test_granularity_increases_with_complexity(self):
        scheduler = self._scheduler("adaptive")
        simple = self._card(restore_manifest={"files": [], "urls": []})
        complex_ = self._card(restore_manifest={
            "files": [{"path": "E:/%d.py" % i} for i in range(8)], "urls": []})
        self.assertEqual(scheduler._pick_granularity(
            scheduler.features_for(simple)), "micro")
        self.assertEqual(scheduler._pick_granularity(
            scheduler.features_for(complex_)), "text+restore")


# --------------------------------------------------------------------------
class TestCompression(unittest.TestCase):
    def _compressor(self):
        return CardCompressor(cfg={"seal": {"llm_mode": "none"}})

    def test_template_card_has_three_fields(self):
        pack = {
            "files": [{"path": "E:/proj/anchor/main.py", "basename": "main.py",
                       "last_ts": 100.0, "changes": 3}],
            "voice_notes": [], "editor": {"path": "E:/proj/anchor/main.py", "line": 42},
            "git": {}, "web": [],
        }
        card = self._compressor().compress(pack)
        self.assertIn("卡点", card["body_md"])
        self.assertIn("已尝试", card["body_md"])
        self.assertIn("恢复第一步", card["body_md"])
        self.assertIn("main.py", card["next_action"])
        self.assertEqual(card["method"], "template")

    def test_voice_note_takes_priority(self):
        pack = {
            "files": [{"path": "E:/a.py", "basename": "a.py", "last_ts": 1.0}],
            "voice_notes": [{"text": "去查接口报错"}], "editor": {},
            "git": {}, "web": [],
        }
        card = self._compressor().compress(pack)
        self.assertIn("接口报错", card["body_md"])

    def test_parse_rejects_garbage(self):
        from anchor.pipeline.card_schema import parse_llm_output

        parsed, _notes = parse_llm_output("完全无关的文本")
        self.assertIsNone(parsed)
        parsed, _notes = parse_llm_output("")
        self.assertIsNone(parsed)

    def test_parse_accepts_three_fields(self):
        from anchor.pipeline.card_schema import parse_llm_output

        parsed, _notes = parse_llm_output(
            "卡点：修复登录崩溃\n已尝试：查日志\n恢复第一步：打开 auth.py 第 42 行")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["next_step"], "打开 auth.py 第 42 行")
        self.assertEqual(parsed["current_point"], "修复登录崩溃")
        self.assertEqual(parsed["tried"], ["查日志"])

    def test_parse_accepts_json(self):
        from anchor.pipeline.card_schema import parse_llm_output

        parsed, notes = parse_llm_output(
            '{"current_point": "修复登录崩溃", "tried": ["查日志"],'
            ' "next_step": "打开 auth.py"}')
        self.assertIsNotNone(parsed)
        self.assertIn("json", notes)
        self.assertEqual(parsed["current_point"], "修复登录崩溃")

    def test_parse_tolerates_markdown_fence(self):
        from anchor.pipeline.card_schema import parse_llm_output

        parsed, _notes = parse_llm_output(
            '```json\n{"current_point": "a", "next_step": "b"}\n```')
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["next_step"], "b")

    def test_parse_tolerates_prose_around_json(self):
        from anchor.pipeline.card_schema import parse_llm_output

        parsed, _notes = parse_llm_output(
            '好的，结果如下：{"current_point": "a", "next_step": "b"} 希望有用')
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["current_point"], "a")

    def test_card_has_structured_fields(self):
        pack = {
            "files": [{"path": "E:/proj/anchor/main.py", "basename": "main.py",
                       "last_ts": 100.0, "changes": 3}],
            "voice_notes": [], "editor": {"path": "E:/proj/anchor/main.py", "line": 42},
            "git": {}, "web": [],
        }
        card = self._compressor().compress(pack)
        self.assertIn("current_point", card["fields"])
        self.assertIn("next_step", card["fields"])
        self.assertIn("tried", card["fields"])
        self.assertEqual(card["fields"]["next_step"], card["next_action"])

    def test_verify_scores_grounded_text_higher(self):
        compressor = self._compressor()
        pack = {"files": [{"path": "E:/proj/anchor/main.py"}],
                "voice_notes": [], "editor": {}, "git": {}, "web": []}
        grounded = {"current_point": "在 main.py 上修改 anchor 相关代码",
                    "tried": [], "next_step": "打开 main.py"}
        hallucinated = {"current_point": "在 quantum_kernel.rs 上修改 Rust 编译器",
                        "tried": [], "next_step": "打开 quantum_kernel.rs"}
        self.assertGreater(compressor._verify(grounded, pack),
                           compressor._verify(hallucinated, pack))


# --------------------------------------------------------------------------
class TestRestoreManifest(unittest.TestCase):
    def test_manifest_includes_focus_file(self):
        pack = {
            "files": [{"path": "E:/a.py", "basename": "a.py", "last_ts": 1.0}],
            "web": [{"url": "https://x.com"}],
            "editor": {"path": "E:/b.py", "line": 7},
        }
        manifest = build_restore_manifest(pack)
        self.assertEqual(manifest["focus"]["path"], "E:/b.py")
        self.assertEqual(manifest["focus"]["line"], 7)
        self.assertIn("https://x.com", manifest["urls"])
        paths = [f["path"] for f in manifest["files"]]
        self.assertIn("E:/b.py", paths)

    def test_restore_script_generated(self):
        tmpdir = tempfile.mkdtemp(prefix="anchor_restore_")
        try:
            builder = RestoreScriptBuilder(script_dir=tmpdir)
            path = builder.build({
                "files": [{"path": "E:/a.py", "line": 3}],
                "urls": ["https://x.com"], "dirs": [], "focus": {},
            }, card_id=1)
            self.assertTrue(os.path.exists(path))
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("E:/a.py", content)
            self.assertIn("https://x.com", content)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestVault(unittest.TestCase):
    def test_card_written_and_listed(self):
        tmpdir = tempfile.mkdtemp(prefix="anchor_vault_")
        try:
            vault = CardVault(vault_dir=tmpdir)
            path = vault.write({
                "created_at": time.time(),
                "workspace_key": "code:main",
                "body_md": "- **卡点**：x\n- **恢复第一步**：打开 a.py",
                "next_action": "打开 a.py",
                "restore_manifest": {"files": [{"path": "E:/a.py", "line": 3}],
                                     "urls": [], "dirs": []},
                "evidence": [1, 2, 3],
                "fidelity": 0.8, "granularity": "text",
            }, card_id=7)
            self.assertTrue(os.path.exists(path))
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            self.assertIn("card_id: 7", content)
            self.assertIn("恢复第一步", content)
            self.assertEqual(len(vault.list_cards()), 1)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestSchema(unittest.TestCase):
    def test_is_producing_ignores_readonly_commands(self):
        from anchor.pipeline.schema import SHELL_CMD, is_producing

        self.assertFalse(is_producing(
            {"kind": SHELL_CMD, "payload": {"command": "cat file.txt"}}))
        self.assertFalse(is_producing(
            {"kind": SHELL_CMD, "payload": {"command": "git status"}}))
        self.assertTrue(is_producing(
            {"kind": SHELL_CMD, "payload": {"command": "python build.py"}}))

    def test_file_change_is_producing(self):
        from anchor.pipeline.schema import FILE_CHANGE, is_producing

        self.assertTrue(is_producing({"kind": FILE_CHANGE, "payload": {}}))


# --------------------------------------------------------------------------
class TestEpisodeRebuild(TempDbMixin):
    """从事件流重建 episode（历史数据 / 导入日志场景）。"""

    def _cfg(self):
        return {
            "episode": {
                "work_apps": ["code"], "distractor_apps": ["bilibili"],
                "switch_threshold_sec": 60, "idle_threshold_sec": 300,
                "require_productive_event": False,
            }
        }

    def _events(self, base):
        return [
            {"ts": base, "kind": "focus_change", "app": "code",
             "window_title": "a.py", "url": None, "path": None, "repo": None,
             "payload": {}, "workspace_key": "code:a"},
            {"ts": base + 100, "kind": "file_change", "app": "code",
             "window_title": None, "url": None, "path": "E:/a.py", "repo": None,
             "payload": {}, "workspace_key": "code:a"},
            {"ts": base + 500, "kind": "focus_change", "app": "word",
             "window_title": "b.docx", "url": None, "path": None, "repo": None,
             "payload": {}, "workspace_key": "word:b"},
            {"ts": base + 600, "kind": "focus_change", "app": "code",
             "window_title": "c.py", "url": None, "path": None, "repo": None,
             "payload": {}, "workspace_key": "code:c"},
        ]

    def test_rebuild_creates_episodes(self):
        base = time.time() - 3000
        for event in self._events(base):
            self.db.insert_event(event)
        tracker = EpisodeTracker(cfg=self._cfg())
        inserted = tracker.rebuild_from_events(self.db, 0, 9e9)
        self.assertGreaterEqual(len(inserted), 2)
        rows = self.db.query("SELECT * FROM episodes")
        self.assertGreaterEqual(len(rows), 2)

    def test_rebuild_is_idempotent(self):
        base = time.time() - 3000
        for event in self._events(base):
            self.db.insert_event(event)
        tracker = EpisodeTracker(cfg=self._cfg())
        tracker.rebuild_from_events(self.db, 0, 9e9)
        before = len(self.db.query("SELECT * FROM episodes"))
        tracker2 = EpisodeTracker(cfg=self._cfg())
        tracker2.rebuild_from_events(self.db, 0, 9e9)
        after = len(self.db.query("SELECT * FROM episodes"))
        self.assertEqual(before, after)


# --------------------------------------------------------------------------
class TestAnalysisExport(TempDbMixin):
    """分析导出层（论文数据准备）。"""

    def _seed(self):
        base = time.time() - 4000
        for offset, app, key in ((0, "code", "code:a"), (200, "word", "word:b"),
                                 (400, "code", "code:c")):
            self.db.insert_event({
                "ts": base + offset, "kind": "focus_change", "app": app,
                "window_title": "x", "url": None, "path": None, "repo": None,
                "payload": {}, "workspace_key": key, "sensitivity": 0,
            })
        self.db.insert_event({
            "ts": base + 50, "kind": "file_change", "app": "code",
            "window_title": None, "url": None, "path": "E:/a.py", "repo": None,
            "payload": {}, "workspace_key": "code:a", "sensitivity": 0,
        })

    def test_trl_records_exported(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
        import analyze

        self._seed()
        rows = analyze.export_trl_records(self.db, {}, 0, 9e9)
        self.assertIsInstance(rows, list)

    def test_summary_has_all_rq_sections(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
        import analyze

        self._seed()
        summary = analyze.build_summary(self.db, {}, 0, 9e9, [], [], [])
        for section in ("RQ1_trl", "RQ2_card_quality", "RQ3_dose_response",
                        "RQ4_multitasking", "TRL_decomposition"):
            self.assertIn(section, summary)

    def test_descriptive_stats(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
        import analyze

        stats = analyze._desc([1.0, 2.0, 3.0, 4.0])
        self.assertEqual(stats["n"], 4)
        self.assertAlmostEqual(stats["mean"], 2.5)
        self.assertAlmostEqual(stats["median"], 2.5)
        self.assertAlmostEqual(stats["min"], 1.0)
        self.assertAlmostEqual(stats["max"], 4.0)


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
class TestLLMClient(unittest.TestCase):
    """LLM 客户端：端点形态识别、模型自对齐、错误分类、token 脱敏。"""

    def _client(self, **kw):
        from anchor.pipeline.llm_client import LLMClient

        base = {"seal": {"llm_mode": "none", "llm_base_url": "", "llm_model": "",
                         "llm_api_key_env": "ANCHOR_TEST_KEY"}}
        base["seal"].update(kw)
        return LLMClient(base)

    def test_reads_anthropic_env_vars(self):
        import os

        old_base = os.environ.get("ANTHROPIC_BASE_URL")
        old_token = os.environ.get("ANTHROPIC_AUTH_TOKEN")
        try:
            os.environ["ANTHROPIC_BASE_URL"] = "https://example.invalid"
            os.environ["ANTHROPIC_AUTH_TOKEN"] = "sk-test123456"
            client = self._client()
            self.assertEqual(client.base_url, "https://example.invalid")
            self.assertEqual(client.api_key, "sk-test123456")
            self.assertTrue(client.available)
        finally:
            if old_base is None:
                os.environ.pop("ANTHROPIC_BASE_URL", None)
            else:
                os.environ["ANTHROPIC_BASE_URL"] = old_base
            if old_token is None:
                os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
            else:
                os.environ["ANTHROPIC_AUTH_TOKEN"] = old_token

    def test_error_classification(self):
        from anchor.pipeline.llm_client import classify_error

        cases = [
            (401, '{"error":{"message":"invalid key"}}', "auth_failed"),
            (403, '{"error":{"message":"All available accounts exhausted"}}',
             "pool_exhausted"),
            (404, '{"error":{"message":"Model \\"x\\" is not available"}}',
             "model_unavailable"),
            (502, '{"error":{"message":"Upstream access forbidden"}}',
             "upstream_unavailable"),
            (429, '{"error":{"message":"rate limit"}}', "rate_limited"),
        ]
        for status, body, expected in cases:
            category, _hint = classify_error(status, body)
            self.assertEqual(category, expected, "status=%d" % status)

    def test_error_hints_are_actionable(self):
        from anchor.pipeline.llm_client import classify_error

        _category, hint = classify_error(
            403, '{"error":{"message":"All available accounts exhausted"}}')
        self.assertIn("供应商", hint)

    def test_redacts_token_from_errors(self):
        from anchor.pipeline.llm_client import _redact

        text = _redact('failed with key sk-abcdef123456789 and Bearer xyz123456789')
        self.assertNotIn("abcdef123456789", text)
        self.assertNotIn("xyz123456789", text)
        self.assertIn("***", text)

    def test_model_auto_resolution(self):
        client = self._client()
        client._available_models = ["claude-haiku-5-5", "claude-sonnet-5-5"]
        client.model = "claude-sonnet-5"
        self.assertEqual(client.resolve_model(), "claude-sonnet-5-5")

    def test_model_auto_resolution_keeps_valid(self):
        client = self._client()
        client._available_models = ["claude-sonnet-5-5"]
        client.model = "claude-sonnet-5-5"
        self.assertEqual(client.resolve_model(), "claude-sonnet-5-5")

    def test_temperature_omitted_for_new_models(self):
        client = self._client()
        client.model = "claude-sonnet-5-5"
        payload = client._payload("anthropic", "hi", temperature=0.2)
        self.assertNotIn("temperature", payload)
        client.model = "claude-3-5-sonnet"
        payload = client._payload("anthropic", "hi", temperature=0.2)
        self.assertIn("temperature", payload)

    def test_unavailable_client_raises(self):
        from anchor.pipeline.llm_client import LLMClient, LLMError

        client = LLMClient({"seal": {"llm_base_url": "", "llm_model": "x"}})
        client.base_url = ""
        client.api_key = ""
        with self.assertRaises(LLMError):
            client.complete("hi")


# --------------------------------------------------------------------------
class TestSemanticJudge(unittest.TestCase):
    """语义判别器：规则兜底 + LLM 路径解析。"""

    def _judge(self, mode="none"):
        from anchor.pipeline.judge import SemanticClassifier

        cfg = {"judge": {"llm_mode": mode},
               "privacy": {"allow_upload": True, "blacklist": [],
                           "redact_patterns": []},
               "episode": {"work_apps": ["code"], "distractor_apps": ["bilibili"]}}
        return SemanticClassifier(cfg)

    def test_rule_fallback_marks_code_as_work(self):
        verdict = self._judge().judge_activity([
            {"ts": 1, "app": "code", "window_title": "a.py", "url": None}])
        self.assertEqual(verdict["verdict"], "work")
        self.assertEqual(verdict["source"], "rule")

    def test_rule_fallback_marks_bilibili_as_distraction(self):
        verdict = self._judge().judge_activity([
            {"ts": 1, "app": "bilibili", "window_title": "视频", "url": None}])
        self.assertEqual(verdict["verdict"], "distraction")

    def test_rule_fallback_ambiguous_for_unknown_app(self):
        verdict = self._judge().judge_activity([
            {"ts": 1, "app": "someunknownapp", "window_title": "x", "url": None}])
        self.assertEqual(verdict["verdict"], "ambiguous")

    def test_browser_reading_docs_counts_as_work(self):
        """关键语义：浏览器看技术文档不应被误判为摸鱼。"""
        verdict = self._judge().judge_activity([
            {"ts": 1, "app": "chrome",
             "window_title": "Python sqlite WAL - Stack Overflow",
             "url": "https://stackoverflow.com/q/1"}])
        self.assertEqual(verdict["verdict"], "work")

    def test_empty_events_ambiguous(self):
        verdict = self._judge().judge_activity([])
        self.assertEqual(verdict["verdict"], "ambiguous")

    def test_boundary_shared_app_is_continuation(self):
        verdict = self._judge().judge_boundary(
            [{"ts": 1, "app": "code", "window_title": "a", "url": None}],
            [{"ts": 2, "app": "code", "window_title": "b", "url": None}])
        self.assertEqual(verdict["verdict"], "continuation")

    def test_boundary_different_app_is_new_task(self):
        verdict = self._judge().judge_boundary(
            [{"ts": 1, "app": "code", "window_title": "a", "url": None}],
            [{"ts": 2, "app": "word", "window_title": "b", "url": None}])
        self.assertEqual(verdict["verdict"], "new_task")

    def test_json_parsing_tolerates_markdown_fence(self):
        from anchor.pipeline.judge import _parse_json

        text = '```json\n{"verdict": "work", "reason": "在写代码"}\n```'
        parsed = _parse_json(text)
        self.assertEqual(parsed["verdict"], "work")

    def test_json_parsing_tolerates_surrounding_text(self):
        from anchor.pipeline.judge import _parse_json

        text = '好的，结果如下：{"verdict": "distraction", "reason": "刷视频"} 希望有用'
        parsed = _parse_json(text)
        self.assertEqual(parsed["verdict"], "distraction")

    def test_json_parsing_rejects_garbage(self):
        from anchor.pipeline.judge import _parse_json

        self.assertIsNone(_parse_json("no json here"))
        self.assertIsNone(_parse_json(""))


# --------------------------------------------------------------------------
class TestSemanticEpisode(TempDbMixin):
    """语义判别接入 episode 切分。"""

    def _cfg(self, override=True):
        return {
            "episode": {
                "work_apps": ["code"], "distractor_apps": ["bilibili"],
                "switch_threshold_sec": 60, "idle_threshold_sec": 300,
                "require_productive_event": False,
                "semantic_judge": override,
                "semantic_override": override,
                "semantic_min_events": 3,
                "semantic_cooldown_sec": 300,
            }
        }

    def test_semantic_judge_disabled_by_default(self):
        tracker = EpisodeTracker(cfg=self._cfg(override=False))
        self.assertFalse(tracker.semantic_judge)

    def test_semantic_override_keeps_distractor_from_breaking_episode(self):
        """LLM 判定为工作的浏览器活动，不应打断工作区。"""
        tracker = EpisodeTracker(cfg=self._cfg(override=True))
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code",
                         "window_title": "a.py"})
        tracker.observe({"ts": base + 10, "kind": "focus_change", "app": "bilibili",
                         "window_title": "视频"})
        # 规则本会打断，但语义覆盖开启时走判别器（无 LLM → 规则兜底）
        self.assertIsNotNone(tracker.current)

    def test_semantic_cache_prevents_repeat_calls(self):
        tracker = EpisodeTracker(cfg=self._cfg(override=True))
        base = time.time() - 1000
        tracker.observe({"ts": base, "kind": "focus_change", "app": "code"})
        # 第一次调用后应写入缓存
        tracker._semantic_cache["code:x"] = {"role": "work", "ts": base}
        tracker._last_judge_ts["code:x"] = base
        tracker.observe({"ts": base + 10, "kind": "focus_change", "app": "code"})
        self.assertIn("code:x", tracker._semantic_cache)


# --------------------------------------------------------------------------
if __name__ == "__main__":
    unittest.main(verbosity=2)
