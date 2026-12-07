"""真实端点下的完整主链路 E2E：离开 → 异步封存 → 切回唤醒 → 产出 → 精确 TRL。

与 flow_e2e.py 的区别：那个用假端点，这个用**真的 Ollama**，
验证「异步封存真的生成了一张 LLM 卡」且「元信息全部落库」。

需要本地 Ollama 已启动并拉取 qwen2.5:7b。
"""

from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.config import get_config  # noqa: E402
from anchor.pipeline.flow import AnchorFlow  # noqa: E402
from anchor.pipeline.schema import (  # noqa: E402
    FILE_CHANGE, FOCUS_CHANGE, make_event,
)
from anchor.storage.db import Database  # noqa: E402
from anchor.storage.vault import CardVault, RestoreScriptBuilder  # noqa: E402

HR = "=" * 68
BASE = "http://localhost:11434"

failures = []


def step(title):
    print("\n%s\n%s\n%s" % (HR, title, HR))


def check(label, cond, detail=""):
    if cond:
        print("  [PASS] %s  → %s" % (label, detail))
    else:
        print("  [FAIL] %s  → %s" % (label, detail))
        failures.append(label)


def main():
    tmpdir = tempfile.mkdtemp(prefix="anchor_real_")
    try:
        step("① 配置：本地端点 + 异步封存")
        cfg = get_config()
        cfg.set_path("seal.llm_mode", "local")
        cfg.set_path("seal.llm_model", "qwen2.5:7b")
        cfg.set_path("seal.llm_base_url", BASE)
        # 关键：隐私保持「不出网」，验证本地端点不被误拦
        cfg.set_path("privacy.allow_upload", False)
        cfg.set_path("flow.mode", "adaptive_card")
        cfg.set_path("flow.leave_threshold_sec", 10)
        cfg.set_path("flow.wake_threshold_sec", 1)
        cfg.set_path("flow.workers", 1)

        db = Database(os.path.join(tmpdir, "real.db"))
        vault = CardVault(vault_dir=os.path.join(tmpdir, "vault"))
        restorer = RestoreScriptBuilder(script_dir=os.path.join(tmpdir, "rs"))

        flow = AnchorFlow(cfg, db, vault=vault, restorer=restorer)
        flow.start()

        base_ts = time.time() - 3600
        ws = "repo:adhdswitch"

        step("② 在工作区干活")
        focus0 = make_event(FOCUS_CHANGE, base_ts, app="cursor",
                            window_title="trl.py - adhdswitch",
                            workspace_key=ws)
        db.insert_event(focus0)
        flow.on_focus_change(focus0)
        for index in range(3):
            event = make_event(FILE_CHANGE, base_ts + index * 10, app="file",
                               path=r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
                               repo=r"E:\yzh_project\adhdswitch",
                               workspace_key=ws)
            db.insert_event(event)
            flow.on_productive_event(event)
        db.insert_episode(ws, base_ts, base_ts + 60, anchor_app="cursor",
                          exit_reason="switch", productive_events=3)
        print("  工作区 %s：3 次文件变更" % ws)

        step("③ 切走 → 触发异步封存")
        away = base_ts + 300
        focus = make_event(FOCUS_CHANGE, away, app="chrome",
                           window_title="Stack Overflow",
                           workspace_key="web:stackoverflow.com")
        db.insert_event(focus)
        flow.on_focus_change(focus)
        flow.tick(away + 20)

        anchors = db.anchors_between(0, time.time() + 1)
        check("锚点已开", len(anchors) >= 1, "%d 个" % len(anchors))
        if not anchors:
            return 1
        anchor = anchors[-1]
        check("锚点状态为 sealing/sealed",
              anchor["status"] in ("sealing", "sealed"), anchor["status"])

        # 等异步封存完成（本地模型要几秒）
        print("  等待异步封存完成…")
        deadline = time.time() + 180
        card_id = None
        while time.time() < deadline:
            row = db.query_one("SELECT card_id FROM anchors WHERE id = ?",
                               (anchor["id"],))
            if row and row["card_id"]:
                card_id = row["card_id"]
                break
            time.sleep(2)
        check("异步封存产出卡片", card_id is not None, "card_id=%s" % card_id)
        if not card_id:
            return 1

        step("④ 卡片内容检查")
        card = db.card_by_id(card_id)
        method = card["method"] or ""
        body = card["body_md"] or ""
        check("走了 LLM 路径（不是模板兜底）", method.startswith("llm"), method)
        check("未降级", not card["degraded"], "degraded=%s" % card["degraded"])
        check("三段结构齐全",
              all(k in body for k in ("卡点", "已尝试", "恢复第一步")))
        check("保真度达标", (card["fidelity"] or 0) >= 0.5,
              "fidelity=%.2f" % (card["fidelity"] or 0))
        check("记录了 prompt_version", bool(card["prompt_version"]),
              card["prompt_version"])
        check("记录了延迟", card["llm_latency_ms"] is not None,
              "%s ms" % card["llm_latency_ms"])
        fields = json.loads(card["fields"] or "{}")
        check("结构化字段已落库",
              all(k in fields for k in ("current_point", "tried", "next_step")),
              ", ".join(sorted(fields)))

        step("⑤ LLM 调用元信息（误差分析的唯一数据源）")
        calls = db.query("SELECT * FROM llm_calls WHERE card_id = ?",
                         (card_id,))
        check("llm_calls 有记录", len(calls) >= 1, "%d 条" % len(calls))
        if calls:
            call = calls[-1]
            check("记录了 prompt_version", bool(call["prompt_version"]))
            check("记录了 input_summary", bool(call["input_summary"]),
                  (call["input_summary"] or "")[:50])
            check("记录了 raw_output", bool(call["raw_output"]),
                  "%d 字符" % len(call["raw_output"] or ""))
            check("记录了 latency_ms", call["latency_ms"] is not None,
                  "%s ms" % call["latency_ms"])
            check("记录了 ok", call["ok"] == 1)
            check("记录了 fidelity", call["fidelity"] is not None)

        step("⑥ 切回唤醒 → 产出 → 精确 TRL")
        back = away + 40
        focus2 = make_event(FOCUS_CHANGE, back, app="cursor",
                            window_title="trl.py - adhdswitch",
                            workspace_key=ws)
        db.insert_event(focus2)
        flow.on_focus_change(focus2)

        shown = db.query("SELECT * FROM events WHERE kind = 'nudge_shown'")
        check("切回后已呈现提示", len(shown) >= 1, "%d 次" % len(shown))

        out = make_event(FILE_CHANGE, back + 45, app="file",
                         path=r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
                         repo=r"E:\yzh_project\adhdswitch",
                         workspace_key=ws)
        db.insert_event(out)
        flow.on_productive_event(out)

        accepted = db.query(
            "SELECT * FROM events WHERE kind = 'nudge_accepted'")
        check("产出被记为隐式采纳", len(accepted) >= 1, "%d 次" % len(accepted))

        card2 = db.card_by_id(card_id)
        check("精确 TRL 已记录", card2["trl_exact"] is not None,
              "trl_exact=%.1f 秒" % (card2["trl_exact"] or 0))
        check("精确 TRL 在合理范围（0~300 秒）",
              0 <= (card2["trl_exact"] or 0) <= 300,
              "%.1f 秒" % (card2["trl_exact"] or 0))

        print("\n[卡片正文]")
        for line in (card["body_md"] or "").splitlines():
            if line.strip():
                print("  | %s" % line)

        flow.stop()

        print("\n" + HR)
        if failures:
            print("失败 %d 项: %s" % (len(failures), ", ".join(failures)))
            return 1
        print("真实端点主链路全部通过 ✓")
        return 0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
