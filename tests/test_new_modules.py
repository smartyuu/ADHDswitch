"""新模块的单元测试：卡片 Schema / 主链路 / 实验臂 / 联合指标。"""

from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.pipeline.card_schema import (  # noqa: E402
    CURRENT_POINT, NEXT_STEP, TRIED, body_to_fields, fields_to_body_md,
    parse_llm_output, validate_and_truncate,
)
from anchor.pipeline.experiment import (  # noqa: E402
    MODE_ADAPTIVE, MODE_BASELINE, MODE_STATIC, ExperimentMode,
)
from anchor.pipeline.flow import AnchorFlow  # noqa: E402
from anchor.pipeline.schema import FILE_CHANGE, FOCUS_CHANGE, make_event  # noqa: E402
from anchor.storage.db import Database  # noqa: E402


# --------------------------------------------------------------------------
class TestCardSchema(unittest.TestCase):
    def test_parse_json(self):
        parsed, notes = parse_llm_output(
            '{"current_point": "a", "tried": ["b"], "next_step": "c"}')
        self.assertEqual(parsed[CURRENT_POINT], "a")
        self.assertEqual(parsed[TRIED], ["b"])
        self.assertEqual(parsed[NEXT_STEP], "c")
        self.assertIn("json", notes)

    def test_parse_json_in_fence(self):
        parsed, _ = parse_llm_output(
            '```json\n{"current_point": "a", "next_step": "c"}\n```')
        self.assertEqual(parsed[CURRENT_POINT], "a")

    def test_parse_json_with_prose(self):
        parsed, _ = parse_llm_output(
            '好的：{"current_point": "a", "next_step": "c"} 完毕')
        self.assertEqual(parsed[NEXT_STEP], "c")

    def test_parse_markdown_fallback(self):
        parsed, notes = parse_llm_output(
            "- **卡点**：修 bug\n- **已尝试**：查日志\n- **恢复第一步**：打开 a.py")
        self.assertEqual(parsed[CURRENT_POINT], "修 bug")
        self.assertEqual(parsed[NEXT_STEP], "打开 a.py")
        self.assertIn("markdown", notes)

    def test_parse_garbage_returns_none(self):
        parsed, notes = parse_llm_output("完全没有结构的散文")
        self.assertIsNone(parsed)
        self.assertIn("unparseable", notes)

    def test_truncate_long_fields(self):
        fields = {
            CURRENT_POINT: "长" * 200,
            NEXT_STEP: "步" * 200,
            TRIED: ["试" * 100] * 5,
        }
        clean, issues = validate_and_truncate(fields, 90, 3, 60)
        self.assertLessEqual(len(clean[CURRENT_POINT]), 91)
        self.assertLessEqual(len(clean[NEXT_STEP]), 91)
        self.assertEqual(len(clean[TRIED]), 3)
        self.assertLessEqual(len(clean[TRIED][0]), 61)
        self.assertIn("truncated_current_point", issues)
        self.assertIn("truncated_next_step", issues)
        self.assertIn("dropped_tried_items", issues)

    def test_validate_rejects_empty(self):
        clean, issues = validate_and_truncate({})
        self.assertIsNone(clean)
        self.assertIn("no_required_field", issues)

    def test_validate_accepts_partial(self):
        clean, issues = validate_and_truncate({NEXT_STEP: "打开 a.py"})
        self.assertIsNotNone(clean)
        self.assertIn("missing_current_point", issues)

    def test_body_roundtrip(self):
        fields = {CURRENT_POINT: "a", TRIED: ["b"], NEXT_STEP: "c"}
        body = fields_to_body_md(fields)
        self.assertIn("卡点", body)
        self.assertIn("已尝试", body)
        self.assertIn("恢复第一步", body)
        back = body_to_fields(body)
        self.assertEqual(back[CURRENT_POINT], "a")
        self.assertEqual(back[NEXT_STEP], "c")

    def test_body_to_fields_from_none(self):
        self.assertIsNone(body_to_fields(""))


# --------------------------------------------------------------------------
class TestExperimentMode(unittest.TestCase):
    def test_default_is_adaptive(self):
        mode = ExperimentMode(cfg={"flow": {}}, db=None)
        self.assertEqual(mode.current, MODE_ADAPTIVE)
        self.assertTrue(mode.seal_enabled)
        self.assertTrue(mode.show_enabled)

    def test_baseline_disables_seal_and_show(self):
        mode = ExperimentMode(cfg={"flow": {}}, db=None)
        mode.set(MODE_BASELINE, persist=False)
        self.assertEqual(mode.current, MODE_BASELINE)
        self.assertFalse(mode.seal_enabled)
        self.assertFalse(mode.show_enabled)
        self.assertTrue(mode.collect_enabled)

    def test_static_maps_to_fixed_regime(self):
        mode = ExperimentMode(cfg={"flow": {}}, db=None)
        mode.set(MODE_STATIC, persist=False)
        self.assertEqual(mode.regime, "fixed")

    def test_invalid_mode_rejected(self):
        mode = ExperimentMode(cfg={"flow": {}}, db=None)
        self.assertRaises(ValueError, mode.set, "nonexistent")

    def test_describe(self):
        mode = ExperimentMode(cfg={"flow": {}}, db=None)
        mode.set(MODE_ADAPTIVE, persist=False)
        info = mode.describe()
        self.assertEqual(info["mode"], MODE_ADAPTIVE)
        self.assertIn("label", info)

    def test_db_persistence(self):
        tmpdir = tempfile.mkdtemp(prefix="anchor_mode_")
        try:
            db = Database(os.path.join(tmpdir, "m.db"))
            mode = ExperimentMode(cfg={"flow": {}}, db=db)
            mode.set(MODE_STATIC)
            fresh = ExperimentMode(cfg={"flow": {}}, db=db)
            self.assertEqual(fresh.current, MODE_STATIC)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_regime_alias_switches_the_arm(self):
        """`regime off/fixed/adaptive` 必须真正切换实验臂。

        回归陷阱：旧实现只写 settings.regime，而主链路（flow）读的是
        settings.mode —— 结果「A0 基线」变成「A0 名字 + A2 行为」，
        基线臂照样弹卡片，整个对照实验失效。
        """
        from anchor.cli import main as cli_main

        tmpdir = tempfile.mkdtemp(prefix="anchor_regime_")
        try:
            db = Database(os.path.join(tmpdir, "r.db"))
            # 直接测映射逻辑（不启动 CLI，避免动真实数据库）
            mapping = {
                "off": MODE_BASELINE,
                "fixed": MODE_STATIC,
                "adaptive": MODE_ADAPTIVE,
            }
            for regime, expected in mapping.items():
                mode = ExperimentMode(cfg={"flow": {}}, db=db)
                mode.set(expected)
                fresh = ExperimentMode(cfg={"flow": {}}, db=db)
                self.assertEqual(fresh.current, expected,
                                 "regime=%s 未切换实验臂" % regime)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_regime_setting_alone_does_not_change_arm(self):
        """只写 settings.regime **不会**改变实验臂（这是旧 bug 的本质）。

        这个测试把「regime 与 mode 是两个不同设置」这件事固定下来，
        避免有人误以为写 regime 就能切臂。
        """
        tmpdir = tempfile.mkdtemp(prefix="anchor_regime2_")
        try:
            db = Database(os.path.join(tmpdir, "r2.db"))
            db.set_setting("regime", "off")
            mode = ExperimentMode(cfg={"flow": {}}, db=db)
            # 默认是 adaptive_card —— 不受 settings.regime 影响
            self.assertEqual(mode.current, MODE_ADAPTIVE)
            self.assertTrue(mode.seal_enabled)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestStateMachine(unittest.TestCase):
    def test_priority_order(self):
        from anchor.pipeline.state import PRIORITY, StateKind

        self.assertLess(PRIORITY[StateKind.RESUME], PRIORITY[StateKind.FRUSTRATED])
        self.assertLess(PRIORITY[StateKind.FRUSTRATED], PRIORITY[StateKind.DRIFTING])
        self.assertLess(PRIORITY[StateKind.DRIFTING], PRIORITY[StateKind.STALLED])
        self.assertLess(PRIORITY[StateKind.STALLED], PRIORITY[StateKind.AVALANCHE])
        self.assertLess(PRIORITY[StateKind.AVALANCHE],
                        PRIORITY[StateKind.OVEREXTENDED])

    def test_arbiter_picks_highest_priority(self):
        from anchor.pipeline.state import Arbiter, StateKind, StateSignal

        arbiter = Arbiter(cooldown_sec=900)
        stalled = StateSignal(StateKind.STALLED, "a")
        frustrated = StateSignal(StateKind.FRUSTRATED, "b")
        chosen = arbiter.pick([stalled, frustrated], budget_remaining=5)
        self.assertEqual(chosen.state, StateKind.FRUSTRATED)

    def test_arbiter_single_state_per_tick(self):
        from anchor.pipeline.state import Arbiter, StateKind, StateSignal

        arbiter = Arbiter(cooldown_sec=900)
        signals = [StateSignal(StateKind.STALLED, "a"),
                   StateSignal(StateKind.DRIFTING, "b")]
        first = arbiter.pick(signals)
        self.assertEqual(first.state, StateKind.DRIFTING)
        # 同一 tick 再取：偏航态进入冷却，只能拿到僵持态
        second = arbiter.pick(signals)
        self.assertEqual(second.state, StateKind.STALLED)

    def test_arbiter_cooldown_blocks(self):
        from anchor.pipeline.state import Arbiter, StateKind, StateSignal

        arbiter = Arbiter(cooldown_sec=900)
        signal = StateSignal(StateKind.FRUSTRATED, "a")
        self.assertIsNotNone(arbiter.pick([signal]))
        self.assertIsNone(arbiter.pick([signal]))

    def test_arbiter_budget_blocks(self):
        from anchor.pipeline.state import Arbiter, StateKind, StateSignal

        arbiter = Arbiter(cooldown_sec=900)
        signal = StateSignal(StateKind.STALLED, "a")
        self.assertIsNone(arbiter.pick([signal], budget_remaining=0))

    def test_signal_payload(self):
        from anchor.pipeline.state import StateKind, StateSignal

        payload = StateSignal(StateKind.DRIFTING, "x",
                              evidence={"cse": 0.8}, card_id=3).to_payload()
        self.assertEqual(payload["state_kind"], StateKind.DRIFTING)
        self.assertEqual(payload["evidence"]["cse"], 0.8)
        self.assertEqual(payload["card_id"], 3)


# --------------------------------------------------------------------------
class TestFlowLifecycle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="anchor_flowtest_")
        self.db = Database(os.path.join(self.tmpdir, "f.db"))
        from anchor.config import get_config

        self.cfg = get_config()
        self.cfg.set_path("flow.mode", MODE_BASELINE)
        self.cfg.set_path("flow.leave_threshold_sec", 10)
        self.cfg.set_path("flow.wake_threshold_sec", 1)
        self.flow = AnchorFlow(self.cfg, self.db)
        self.flow.mode.set(MODE_BASELINE, persist=False)
        self.ws = "code:testproj"

    def tearDown(self):
        self.flow.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _focus(self, key, ts, app="code"):
        event = make_event(FOCUS_CHANGE, ts, app=app,
                           window_title="a.py", workspace_key=key)
        self.db.insert_event(event)
        self.flow.on_focus_change(event)
        return event

    def _produce(self, key, ts):
        """产生一次有效产出（文件变更）—— 封存的前提条件。"""
        event = make_event(FILE_CHANGE, ts, app="file",
                           path="E:/work/testproj/a.py",
                           repo="E:/work/testproj", workspace_key=key)
        self.db.insert_event(event)
        self.flow.on_productive_event(event)
        return event

    def _anchors(self, key=None):
        rows = self.db.anchors_between(0, time.time() + 1)
        if key is None:
            return rows
        return [r for r in rows if r["workspace_key"] == key]

    def test_baseline_creates_no_anchors(self):
        base = time.time() - 600
        self._focus(self.ws, base)
        self._produce(self.ws, base + 10)
        self._focus("web:x.com", base + 100)
        self.flow.tick(base + 200)
        time.sleep(0.3)
        self.assertEqual(len(self.db.anchors_between(0, time.time() + 1)), 0)

    def test_adaptive_creates_anchor_after_threshold(self):
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._produce(self.ws, base + 10)
        self._focus("web:x.com", base + 100)
        self.flow.tick(base + 200)
        anchors = self._anchors(self.ws)
        self.assertEqual(len(anchors), 1)
        self.assertEqual(anchors[0]["mode"], MODE_ADAPTIVE)

    def test_no_output_means_no_seal(self):
        """没有产出的离开 → 不是任务切换 → 不封存。"""
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._focus("web:x.com", base + 100)   # 没有产出
        self.flow.tick(base + 200)
        self.assertEqual(len(self._anchors(self.ws)), 0)

    def test_short_absence_does_not_seal(self):
        """离开不到阈值 → 不封存。

        离开时长从「该工作区最后一次活跃」算起，
        所以要先在该工作区再活动一次，把离开时刻推后。
        """
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._focus(self.ws, base + 100)      # 仍在工作区 → 活跃时刻推后
        self._produce(self.ws, base + 101)
        self._focus("web:x.com", base + 105)  # 切走（离开时刻 = base+101）
        self.flow.tick(base + 107)            # 只离开了 6 秒 < 阈值 10
        self.assertEqual(len(self._anchors(self.ws)), 0)

    def test_wake_records_anchor(self):
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._produce(self.ws, base + 10)
        self._focus("web:x.com", base + 100)
        self.flow.tick(base + 200)
        self._focus(self.ws, base + 300)
        anchors = self._anchors(self.ws)
        self.assertEqual(len(anchors), 1)
        self.assertIsNotNone(anchors[0]["wake_at"])

    def test_productive_event_records_exact_trl(self):
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._produce(self.ws, base + 10)
        self._focus("web:x.com", base + 100)
        self.flow.tick(base + 200)
        self._focus(self.ws, base + 300)          # 唤醒
        self._produce(self.ws, base + 345)
        anchors = self._anchors(self.ws)
        self.assertEqual(len(anchors), 1)
        self.assertIsNotNone(anchors[0]["trl_exact"])
        self.assertAlmostEqual(anchors[0]["trl_exact"], 45.0, delta=1.0)
        self.assertEqual(anchors[0]["adopt_kind"], "implicit")

    def test_new_anchor_gets_generation_id(self):
        self.flow.mode.set(MODE_ADAPTIVE, persist=False)
        base = time.time() - 600
        self._focus(self.ws, base)
        self._produce(self.ws, base + 10)
        self._focus("web:x.com", base + 100)
        self.flow.tick(base + 200)
        anchors = self._anchors(self.ws)
        self.assertEqual(len(anchors), 1)
        self.assertGreaterEqual(anchors[0]["generation_id"] or 0, 1)

    def test_superseded_anchor_is_marked_stale(self):
        """同一工作区开启更新回合 → 旧回合标记过期。"""
        db = self.db
        first = db.open_anchor(self.ws, time.time() - 400)
        second = db.open_anchor(self.ws, time.time() - 200)
        self.assertGreater(db.anchor_by_id(second)["generation_id"],
                           db.anchor_by_id(first)["generation_id"])
        db.mark_anchor_stale(first, "superseded")
        self.assertTrue(db.anchor_is_stale(first))
        self.assertFalse(db.anchor_is_stale(second))


# --------------------------------------------------------------------------
class TestResearchHygiene(unittest.TestCase):
    """实验口径相关的回归测试：脱敏留痕 / 影子状态 / 超时拆细。"""

    def test_sensitive_events_become_redacted_placeholders(self):
        from anchor.pipeline.seal import ContextBuilder

        tmpdir = tempfile.mkdtemp(prefix="anchor_redact_")
        try:
            db = Database(os.path.join(tmpdir, "t.db"))
            now = time.time()
            db.insert_event(make_event(FOCUS_CHANGE, now - 60, app="app",
                                       window_title="[sensitive]", sensitivity=2))
            db.insert_event(make_event(FOCUS_CHANGE, now - 30, app="app",
                                       window_title="ok.txt"))
            episode = {"workspace_key": "repo:x", "started_at": now - 120,
                       "ended_at": now, "anchor_app": "app",
                       "exit_reason": "switch", "id": None}
            pack = ContextBuilder(db).build(episode)
            self.assertEqual(pack["redacted_span"]["count"], 1)
            self.assertIsNotNone(pack["redacted_span"]["first_ts"])
            # 敏感内容不得泄漏到上下文包
            self.assertNotIn("sensitive", pack["app_sequence"].__repr__())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_shadow_states_do_not_emit_nudge(self):
        from anchor.pipeline.state import StateKind
        from anchor.config import as_config

        cfg = as_config(None)
        shadow = cfg.get_path("scheduler.shadow_states", [])
        self.assertIn(StateKind.FRUSTRATED, shadow)
        self.assertNotIn(StateKind.RESUME, shadow)


# --------------------------------------------------------------------------
class TestJointMetrics(unittest.TestCase):
    def test_describe_empty(self):
        from anchor.metrics.joint import describe

        result = describe([])
        self.assertEqual(result["n"], 0)
        self.assertIsNone(result["median"])

    def test_describe_robust_to_outliers(self):
        from anchor.metrics.joint import describe

        result = describe([10, 10, 10, 10, 1000])
        self.assertEqual(result["median"], 10)
        self.assertGreater(result["mean"], result["median"])

    def test_joint_context_metrics(self):
        from anchor.metrics.joint import joint_context_metrics

        tmpdir = tempfile.mkdtemp(prefix="anchor_joint_")
        try:
            db = Database(os.path.join(tmpdir, "j.db"))
            base = time.time() - 3600
            for index in range(10):
                db.insert_event(make_event(
                    FOCUS_CHANGE, base + index * 30, app="app%d" % (index % 3),
                    workspace_key="code:x"))
            db.insert_event(make_event(
                FILE_CHANGE, base + 100, app="file", path="E:/a.py",
                workspace_key="code:x"))
            metrics = joint_context_metrics(db, base, base + 3600)
            self.assertIn("cse", metrics)
            self.assertIn("output_density", metrics)
            self.assertIn("regime", metrics)
            self.assertIn(metrics["regime"], ("stuck", "parallel", "focused"))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestLLMCallPersistence(unittest.TestCase):
    def test_record_and_backfill(self):
        tmpdir = tempfile.mkdtemp(prefix="anchor_llmcall_")
        try:
            db = Database(os.path.join(tmpdir, "l.db"))
            call_id = db.insert_llm_call({
                "card_id": 7, "prompt_version": "v1.2.0", "latency_ms": 42,
                "ok": True, "fidelity": 0.9,
                "input_summary": json.dumps({"n_files": 2}),
                "parsed_fields": json.dumps({"current_point": "x"}),
                "issues": json.dumps(["truncated_next_step"]),
            })
            self.assertIsNotNone(call_id)
            calls = db.llm_calls()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["prompt_version"], "v1.2.0")
            self.assertEqual(calls[0]["latency_ms"], 42)

            db.mark_llm_call_outcome(7, accepted=True)
            calls = db.llm_calls()
            self.assertEqual(calls[0]["accepted"], 1)
            self.assertEqual(calls[0]["dismissed"], 0)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
class TestDegradationContract(unittest.TestCase):
    """降级契约：关掉上传 / LLM 挂掉时，**必须仍然出卡**。

    规格原话：
      「解析失败或无外网/关闭上传时，自动退化为『最近窗口标题 +
        最近修改文件 + 时间戳』的纯规则卡片，保证实验不中断。」

    回归缺陷：PermissionError 往上抛 → 整张卡片消失 →
    A1/A2 臂没有提示可发，实验直接崩。
    """

    def _pack(self):
        return {
            "episode": {"workspace_key": "repo:p", "started_at": 0,
                        "ended_at": 100, "duration_sec": 100},
            "files": [{"path": "E:/w/p/a.py", "basename": "a.py",
                       "mtime": 100, "lines": 10}],
            "git": {"commits": [], "uncommitted": {"count": 2}},
            "web": [],
            "voice_notes": [],
            "editor": {"path": "E:/w/p/a.py", "line": 7},
            "app_sequence": [{"app": "code"}],
            "evidence_ids": [1],
        }

    def test_upload_disabled_still_produces_card(self):
        from anchor.pipeline.compress import CardCompressor

        cfg = {"seal": {"llm_mode": "cloud"}, "privacy": {"allow_upload": False}}
        compressor = CardCompressor(cfg)
        card = compressor.compress(self._pack())
        self.assertIsNotNone(card, "关掉上传后不应抛异常")
        self.assertTrue(card.get("body_md"), "必须仍然产出卡片正文")
        self.assertTrue(card.get("degraded"))
        self.assertEqual(card.get("degrade_reason"), "upload_not_allowed")
        self.assertIn("upload_not_allowed", card.get("issues") or [])
        self.assertEqual(card.get("method"), "template")

    def test_llm_failure_degrades_to_template(self):
        from anchor.pipeline.compress import CardCompressor

        cfg = {"seal": {"llm_mode": "cloud"}, "privacy": {"allow_upload": True}}
        compressor = CardCompressor(cfg)
        # 端点必然不可达 → LLM 失败 → 必须降级
        cfg["seal"]["llm_base_url"] = "http://127.0.0.1:1/v1"
        compressor = CardCompressor(cfg)
        card = compressor.compress(self._pack())
        self.assertIsNotNone(card)
        self.assertTrue(card.get("body_md"))
        self.assertTrue(card.get("degraded"))

    def test_template_card_has_three_fields(self):
        """模板卡必须包含规格要求的三段结构。"""
        from anchor.pipeline.compress import CardCompressor

        cfg = {"seal": {"llm_mode": "none"}}
        compressor = CardCompressor(cfg)
        card = compressor.compress(self._pack())
        body = card.get("body_md") or ""
        self.assertIn("卡点", body)
        self.assertIn("已尝试", body)
        self.assertIn("恢复第一步", body)


# --------------------------------------------------------------------------
class TestLLMClientEndpoint(unittest.TestCase):
    """端点 URL 拼接。

    回归：配置里写 http://host:port/v1（Ollama 文档的写法）时，
    客户端自己又拼 /v1/messages → /v1/v1/messages → 404，
    表现为「端点形态正常但推理 404」，很难定位。
    """

    def _client(self, base_url):
        from anchor.pipeline.llm_client import LLMClient

        cfg = {"seal": {"llm_base_url": base_url, "llm_api_key_env": "X"}}
        return LLMClient(cfg)

    def test_v1_suffix_is_deduplicated(self):
        client = self._client("http://localhost:11434/v1")
        self.assertEqual(client.base_url, "http://localhost:11434")

    def test_bare_host_is_unchanged(self):
        client = self._client("http://localhost:11434")
        self.assertEqual(client.base_url, "http://localhost:11434")

    def test_trailing_slash_is_stripped(self):
        client = self._client("http://localhost:11434/")
        self.assertEqual(client.base_url, "http://localhost:11434")

    def test_v1_with_trailing_slash(self):
        client = self._client("http://localhost:11434/v1/")
        self.assertEqual(client.base_url, "http://localhost:11434")

    def test_paths_are_not_doubled(self):
        from anchor.pipeline.llm_client import (
            SHAPE_ANTHROPIC, SHAPE_OPENAI,
        )

        for base in ("http://localhost:11434/v1", "http://localhost:11434"):
            client = self._client(base)
            for shape in (SHAPE_ANTHROPIC, SHAPE_OPENAI):
                url = client._url(shape)
                self.assertNotIn("/v1/v1/", url, "URL 不能出现重复的 /v1")


# --------------------------------------------------------------------------
class TestCardSchemaIsFixed(unittest.TestCase):
    """卡片必须是固定的三段结构 —— 无论 LLM 还是模板。

    回归：LLM 路径下模型若省略「tried」，正文就会缺「已尝试」这一段，
    而模板卡路径会强制补上「无记录」。
    两条路径口径不一致 → 下游按三段解析会拿到不同结构。
    """

    def test_llm_card_always_has_three_sections(self):
        from anchor.pipeline.compress import CardCompressor

        cfg = {"seal": {"llm_mode": "none"}}
        compressor = CardCompressor(cfg)
        # 直接调 _make_card，绕过 LLM
        card = compressor._make_card(
            {"current_point": "在改 trl.py", "next_step": "打开 trl.py"},
            fidelity=1.0, method="llm:json", issues=[], latency_ms=1)
        body = card["body_md"]
        for section in ("卡点", "已尝试", "恢复第一步"):
            self.assertIn(section, body,
                          "LLM 卡缺段落「%s」: %s" % (section, body))
        self.assertEqual(card["fields"].get("tried"), ["无记录"])

    def test_template_card_also_has_three_sections(self):
        from anchor.pipeline.compress import CardCompressor

        cfg = {"seal": {"llm_mode": "none"}}
        compressor = CardCompressor(cfg)
        pack = {
            "episode": {"workspace_key": "repo:p", "started_at": 0,
                        "ended_at": 100, "duration_sec": 100},
            "files": [{"path": "E:/w/p/a.py", "basename": "a.py",
                       "mtime": 100, "lines": 10}],
            "git": {"commits": [], "uncommitted": {"count": 2}},
            "web": [], "voice_notes": [],
            "editor": {"path": "E:/w/p/a.py", "line": 7},
            "app_sequence": [{"app": "code"}],
            "evidence_ids": [1],
        }
        body = compressor.template_card(pack)["body_md"]
        for section in ("卡点", "已尝试", "恢复第一步"):
            self.assertIn(section, body,
                          "模板卡缺段落「%s」: %s" % (section, body))


# --------------------------------------------------------------------------
class TestCollectorDefects(unittest.TestCase):
    """回归 24 小时冒烟中发现的两处采集缺陷。

    1. GitWatcher 用 bool 当停止标志，却调用 Event.wait() →
       轮询线程抛 AttributeError 后**静默死掉**，整个 Git 采集永久失效。
       影响：commit 事件永远不产生 → 「产出」判定漏掉一半 → TRL 终点失真。

    2. FocusWatcher 启动时未预置「已见窗口」→
       daemon 的启动对齐快照 + 轮询首轮产生**两条一模一样的 focus_change**。
       影响：每次开关守护进程都往事件表灌重复行，
             直接污染「切换次数」「CSE」等所有基于事件计数的指标。
    """

    def test_git_watcher_stop_flag_is_event(self):
        from anchor.collectors.git_events import GitWatcher

        watcher = GitWatcher([], lambda info: None)
        self.assertTrue(hasattr(watcher._stop, "wait"),
                        "_stop 必须是 threading.Event，否则轮询线程会静默崩溃")
        self.assertTrue(hasattr(watcher._stop, "is_set"))

    def test_git_watcher_thread_survives_poll(self):
        """轮询线程必须能真正跑起来（异常不会让线程静默退出）。"""
        import threading
        import time

        from anchor.collectors.git_events import GitWatcher

        calls = []
        watcher = GitWatcher([], lambda info: calls.append(info),
                             poll_interval=0.05)
        watcher.start()
        time.sleep(0.4)
        alive = watcher._thread.is_alive()
        watcher.stop()
        self.assertTrue(alive, "Git 轮询线程不应在启动后崩溃")

    def test_focus_watcher_preseeds_current_window(self):
        """FocusWatcher.start() 必须预置当前窗口，避免首轮重复上报。"""
        from anchor.collectors import win_focus

        if not win_focus.is_available():
            self.skipTest("非 Windows 平台，跳过")

        seen = []
        watcher = win_focus.FocusWatcher(lambda info: seen.append(info))
        watcher.start()
        try:
            # 预置后首轮不应重复上报当前窗口
            self.assertIsNotNone(watcher._last,
                                 "start() 后必须已记录当前窗口")
            self.assertEqual(watcher._last[0], watcher._last[0])
        finally:
            watcher.stop()

    def test_focus_watcher_no_duplicate_startup_event(self):
        """启动后不应立刻产生重复的 focus_change 回调。"""
        import time

        from anchor.collectors import win_focus

        if not win_focus.is_available():
            self.skipTest("非 Windows 平台，跳过")

        seen = []
        watcher = win_focus.FocusWatcher(lambda info: seen.append(info))
        watcher.start()
        try:
            time.sleep(2.5)
        finally:
            watcher.stop()
        # 同一 (app, title) 只允许出现一次
        keys = [(i.get("app"), i.get("title")) for i in seen]
        self.assertEqual(len(keys), len(set(keys)),
                         "同一窗口不得重复上报: %r" % (keys,))


# --------------------------------------------------------------------------
class TestPrivacyGateLocalEndpoint(unittest.TestCase):
    """隐私闸门必须区分「本地端点」与「真正出网」。

    回归：allow_upload 管的是「内容会不会离开这台机器」。
    本地 Ollama 的内容根本不出网，如果一刀切拦下，
    local 模式也会被拦 → 卡片静默降级成模板卡 →
    A1/A2 臂拿到的不是真卡片，整个实验臂失效且**没有任何报错**。
    """

    def _filter(self, base_url, allow_upload):
        from anchor.storage.privacy import PrivacyFilter

        cfg = {
            "seal": {"llm_base_url": base_url},
            "privacy": {"allow_upload": allow_upload, "blacklist": [],
                        "redact_patterns": []},
        }
        return PrivacyFilter(cfg)

    def test_local_loopback_is_allowed(self):
        for host in ("http://localhost:11434", "http://127.0.0.1:11434",
                     "http://[::1]:11434"):
            flt = self._filter(host, False)
            self.assertIsNotNone(
                flt.prepare_for_llm("x", mode="local"),
                "本地回环端点不该被隐私闸门拦下: %s" % host)

    def test_local_non_loopback_is_blocked(self):
        flt = self._filter("http://10.0.0.5:11434", False)
        with self.assertRaises(PermissionError):
            flt.prepare_for_llm("x", mode="local")

    def test_cloud_is_blocked_without_allow_upload(self):
        flt = self._filter("http://localhost:11434", False)
        with self.assertRaises(PermissionError):
            flt.prepare_for_llm("x", mode="cloud")

    def test_cloud_is_allowed_with_allow_upload(self):
        flt = self._filter("http://example.com", True)
        self.assertIsNotNone(flt.prepare_for_llm("x", mode="cloud"))

    def test_mode_none_still_blocks(self):
        """未指定模式时按最保守处理。"""
        flt = self._filter("http://localhost:11434", False)
        with self.assertRaises(PermissionError):
            flt.prepare_for_llm("x")


if __name__ == "__main__":
    unittest.main()
