"""端到端验证导出数据（用合成数据，不污染真实库）。

跑一遍完整链路：采集 → episode → 封存 → 卡片 → 切回唤醒 → 埋点 → 导出，
然后检查导出的 CSV/JSON/MD 是否包含规格要求的全部字段。

用法：
    python scripts/export_e2e.py
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.pipeline.schema import (  # noqa: E402
    FILE_CHANGE, FOCUS_CHANGE, make_event,
)
from anchor.storage.db import Database  # noqa: E402

HR = "─" * 68


def main():
    tmpdir = tempfile.mkdtemp(prefix="anchor_export_")
    try:
        run(tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def run(tmpdir):
    from anchor.config import get_config
    from anchor.pipeline.flow import AnchorFlow

    cfg = get_config()
    db = Database(os.path.join(tmpdir, "e.db"))
    flow = AnchorFlow(cfg, db)
    flow.mode.set("adaptive_card", persist=False)
    flow.start()   # 启动异步封存线程

    base = time.time() - 7200
    ws = "repo:anchorproj"

    print(HR)
    print("合成一次完整的「离开 → 封存 → 切回 → 产出 → 采纳」")
    print(HR)

    # --- 在工作区里干活 ---
    for i in range(6):
        ts = base + i * 30
        focus_ev = make_event(
            FOCUS_CHANGE, ts, app="code",
            window_title="trl.py - anchorproj - Cursor",
            workspace_key=ws)
        db.insert_event(focus_ev)
        file_ev = make_event(
            FILE_CHANGE, ts + 5, app="file",
            path="E:/work/anchorproj/metrics/trl.py",
            repo="E:/work/anchorproj", workspace_key=ws)
        db.insert_event(file_ev)
        flow.on_focus_change(focus_ev)
        flow.on_productive_event(file_ev)

    # --- 离开 ---
    depart = base + 400
    ev = make_event(FOCUS_CHANGE, depart, app="chrome",
                    window_title="Stack Overflow - sqlite WAL",
                    workspace_key="web:stackoverflow.com")
    db.insert_event(ev)
    flow.on_focus_change(ev)

    # --- 超过阈值 → 触发封存 ---
    flow.tick(depart + 400)
    time.sleep(1.5)   # 等异步封存完成

    anchors = db.anchors_between(0, time.time() + 1)
    print("\n【1】封存")
    print("  锚点数: %d" % len(anchors))
    if not anchors:
        print("  ✗ 没有生成锚点")
        return
    a = anchors[0]
    print("  锚点 #%d ws=%s card_id=%s" % (a["id"], a["workspace_key"],
                                          a["card_id"]))
    card = db.card_by_id(a["card_id"]) if a["card_id"] else None
    if card:
        print("  卡片 method=%s degraded=%s fidelity=%s"
              % (card["method"], card["degraded"], card["fidelity"]))
        print("  卡片内容: %s"
              % (card["body_md"] or "")[:70].replace("\n", " | "))
    else:
        print("  ✗ 卡片未生成")

    # --- 切回 → 唤醒 ---
    wake = depart + 600
    ev2 = make_event(FOCUS_CHANGE, wake, app="code",
                     window_title="trl.py - anchorproj - Cursor",
                     workspace_key=ws)
    db.insert_event(ev2)
    flow.on_focus_change(ev2)
    time.sleep(0.3)

    # --- 产生产出 → 隐式采纳 + 精确 TRL ---
    out = wake + 45
    ev3 = make_event(FILE_CHANGE, out, app="file",
                     path="E:/work/anchorproj/metrics/trl.py",
                     repo="E:/work/anchorproj", workspace_key=ws)
    db.insert_event(ev3)
    flow.on_productive_event(ev3)

    anchors = db.anchors_between(0, time.time() + 1)
    a = anchors[0]
    print("\n【2】切回唤醒与埋点")
    print("  wake_at        : %s" % ("有" if a["wake_at"] else "无"))
    print("  shown_at       : %s" % ("有" if a["shown_at"] else "无"))
    print("  first_output_at: %s" % ("有" if a["first_output_at"] else "无"))
    print("  trl_exact      : %s 秒" % a["trl_exact"])
    print("  trl_total      : %s 秒" % a["trl_total"])
    print("  adopted        : %s (%s)" % (a["adopted"], a["adopt_kind"]))
    print("  status         : %s" % a["status"])

    nudges = db.query("SELECT * FROM events WHERE kind = 'nudge_shown'")
    print("  nudge_shown 事件: %d 条" % len(nudges))

    calls = db.llm_calls_between(0, time.time() + 1)
    print("\n【3】LLM 调用元信息（误差分析数据源）")
    print("  记录数: %d" % len(calls))
    if calls:
        c = calls[0]
        for field in ("prompt_version", "input_chars", "latency_ms",
                      "ok", "degraded", "degrade_reason", "fidelity",
                      "accepted", "dismissed"):
            print("    %-16s %s" % (field, c[field]))
        print("    input_summary  %s" % (c["input_summary"] or "")[:60])

    print("\n【4】导出")
    sys.path.insert(0, ROOT)
    from scripts.export_data import export_all, summary_text

    out_dir = os.path.join(tmpdir, "export")
    os.makedirs(out_dir)
    stats = export_all(db, 0, time.time() + 1, out_dir)
    for name, count in stats.items():
        print("    %-24s %d 行" % (name, count))

    print("\n【5】规格核对")
    with open(os.path.join(out_dir, "llm_calls.csv"), encoding="utf-8") as fh:
        fields = fh.readline().strip().split(",")
    required_llm = ["prompt_version", "input_summary", "raw_output",
                    "latency_ms", "accepted", "dismissed"]
    missing = [f for f in required_llm if f not in fields]
    print("  llm_calls 必需字段: %s" % ("✓ 齐全" if not missing
                                        else "✗ 缺 %s" % missing))

    with open(os.path.join(out_dir, "anchors.csv"), encoding="utf-8") as fh:
        afields = fh.readline().strip().split(",")
    required_anchor = ["trl_exact_sec", "trl_total_sec", "adopted",
                       "dismissed", "adopt_kind", "wake_at", "shown_at"]
    missing = [f for f in required_anchor if f not in afields]
    print("  anchors 必需字段 : %s" % ("✓ 齐全" if not missing
                                        else "✗ 缺 %s" % missing))

    with open(os.path.join(out_dir, "episodes.csv"), encoding="utf-8") as fh:
        print("  episodes 行数    : %d" % (sum(1 for _ in fh) - 1))

    text = summary_text(db, 0, time.time() + 1)
    checks = [
        ("TRL 中位数", "中位数" in text),
        ("TRL 均值", "均值" in text),
        ("TRL 截尾均值", "截尾均值" in text),
        ("CSE", "CSE" in text),
        ("产出密度", "产出密度" in text),
        ("联合判读", "卡住乱切" in text and "多线并行" in text),
        ("均值拉偏警告", "拉偏" in text),
    ]
    for label, ok in checks:
        print("  报告含「%s」: %s" % (label, "✓" if ok else "✗"))

    print("\n【6】指标摘要节选")
    for line in text.splitlines():
        if any(k in line for k in ("trl_exact", "trl_total", "CSE",
                                   "产出密度", "判读", "锚点数")):
            print("  " + line.strip())


if __name__ == "__main__":
    sys.exit(main())
