# -*- coding: utf-8 -*-
"""在真实库里注入一个 episode，走完整 LLM 封存链路，验证端到端出卡。

只写入 data/anchor.db 与 vault/，不碰其它数据。
"""
from __future__ import print_function

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.config import get_config  # noqa: E402
from anchor.pipeline.flow import AnchorFlow  # noqa: E402
from anchor.pipeline.schema import (  # noqa: E402
    FILE_CHANGE, FOCUS_CHANGE, make_event,
)
from anchor.storage.db import Database  # noqa: E402


def main():
    cfg = get_config()
    print("seal.llm_mode   = %s" % cfg.get_path("seal.llm_mode"))
    print("seal.llm_model  = %s" % cfg.get_path("seal.llm_model"))
    print("seal.llm_shape  = %s" % cfg.get_path("seal.llm_shape"))
    print("llm_base_url    = %s" % cfg.get_path("seal.llm_base_url"))
    print("allow_upload    = %s" % cfg.get_path("privacy.allow_upload"))

    db = Database(os.path.join(ROOT, "data", "anchor.db"))
    flow = AnchorFlow(cfg, db)
    flow.start()

    now = time.time()
    ws = "repo:adhdswitch"

    # 1) 在工作区干活（产出事件）
    for index in range(4):
        event = make_event(
            FILE_CHANGE, now - 600 + index * 20, app="file",
            path=r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
            repo=r"E:\yzh_project\adhdswitch", workspace_key=ws)
        db.insert_event(event)

    db.insert_episode(ws, now - 600, now - 300, anchor_app="cursor",
                      exit_reason="switch", productive_events=4)
    print("\n已注入 episode: %s" % ws)

    # 1.5) 先把前台切到工作区，让 flow 记住 active_ws，
    #      否则下一步的切换不会被识别成「离开」。
    in_ws = make_event(FOCUS_CHANGE, now - 650, app="cursor",
                       window_title="trl.py - adhdswitch",
                       workspace_key=ws)
    db.insert_event(in_ws)
    flow.on_focus_change(in_ws)

    # 2) 切走 → 触发封存
    away = make_event(FOCUS_CHANGE, now - 200, app="chrome",
                      window_title="Stack Overflow",
                      workspace_key="web:stackoverflow.com")
    db.insert_event(away)
    flow.on_focus_change(away)
    flow.tick(now - 100)
    flow.tick(now - 50)

    # 3) 等异步封存
    print("等待异步封存（真实 LLM 调用）…")
    deadline = time.time() + 120
    card_id = None
    while time.time() < deadline:
        rows = db.query(
            "SELECT card_id, status FROM anchors ORDER BY id DESC LIMIT 1")
        if rows and rows[0]["card_id"]:
            card_id = rows[0]["card_id"]
            break
        time.sleep(2)

    if not card_id:
        print("✗ 未生成卡片")
        flow.stop()
        return 1

    card = db.card_by_id(card_id)
    print("\n=== 卡片 #%s ===" % card_id)
    print("method    : %s" % card["method"])
    print("fidelity  : %s" % card["fidelity"])
    print("latency   : %s ms" % card["llm_latency_ms"])
    print("degraded  : %s" % card["degraded"])
    print("prompt_ver: %s" % card["prompt_version"])
    print("--- 正文 ---")
    for line in (card["body_md"] or "").splitlines():
        if line.strip():
            print("  %s" % line)

    calls = db.query("SELECT * FROM llm_calls WHERE card_id = ?", (card_id,))
    print("\n--- llm_calls (%d 条) ---" % len(calls))
    for call in calls:
        print("  model=%s mode=%s latency=%sms ok=%s degraded=%s fidelity=%s"
              % (call["model"], call["mode"], call["latency_ms"], call["ok"],
                 call["degraded"], call["fidelity"]))

    flow.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
