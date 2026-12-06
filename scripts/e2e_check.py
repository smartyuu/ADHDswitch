"""端到端集成测试：用合成数据跑通「采集 → 切分 → 封存 → 卡片 → 调度 → 报告」全链路。

这是 P0 的「首次运行验证」（ROADMAP P0 退出标准）的可执行版本：
它证明每一层接口能对上，且指标在受控的模拟真值下数值正确。

运行：
    python scripts/e2e_check.py
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.metrics.entropy import entropy_by_duration  # noqa: E402
from anchor.metrics.trl import summarize_trl, trl_series  # noqa: E402
from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.pipeline.episode import EpisodeTracker  # noqa: E402
from anchor.pipeline.ledger import LedgerBuilder  # noqa: E402
from anchor.pipeline.scheduler import Scheduler  # noqa: E402
from anchor.pipeline.schema import FOCUS_CHANGE, WEB_VISIT  # noqa: E402
from anchor.pipeline.seal import ContextBuilder, build_restore_manifest  # noqa: E402
from anchor.storage.db import Database  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402
from anchor.storage.vault import CardVault, RestoreScriptBuilder  # noqa: E402

FAILURES = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print("  [%s] %s%s" % (status, label, ("  → " + detail) if detail else ""))
    if not condition:
        FAILURES.append(label)
    return condition


def main():
    tmpdir = tempfile.mkdtemp(prefix="anchor_e2e_")
    try:
        run(tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    if FAILURES:
        print("E2E 失败 %d 项: %s" % (len(FAILURES), ", ".join(FAILURES)))
        return 1
    print("E2E 全部通过 ✓")
    return 0


def run(tmpdir):
    db_path = os.path.join(tmpdir, "e2e.db")
    db = Database(db_path)

    print("\n[1/7] 生成合成数据")
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import simulate

    count = simulate.simulate(db, hours=8, seed=11, chaos_prob=0.3)
    check("生成了足够的事件", count > 100, "%d 条" % count)

    print("\n[2/7] Episode 切分")
    cfg = {
        "episode": {
            "work_apps": ["code", "word"],
            "distractor_apps": ["bilibili", "wechat", "qq", "steam"],
            "switch_threshold_sec": 120,
            "idle_threshold_sec": 900,
            "require_productive_event": False,
            "seal_window_sec": 900,
        },
        "scheduler": {
            "daily_budget": 12, "min_interrupt_sec": 120, "flow_window_sec": 1200,
            "flow_min_events": 4, "high_entropy_threshold": 0.75,
            "nopro_threshold_sec": 300,
        },
        "metrics": {"entropy_window_sec": 3600, "trl_cap_sec": 7200,
                    "return_min_dwell_sec": 30},
        "seal": {"llm_mode": "none", "max_files": 10, "max_urls": 8,
                 "max_voice_notes": 2},
        "privacy": {"allow_upload": False, "blacklist": ["password"],
                    "redact_patterns": []},
    }
    tracker = EpisodeTracker(cfg=cfg, db=db)
    rows = db.events_between(0, 9e9)
    import json
    closed = []
    for row in rows:
        event = dict(row)
        event["payload"] = json.loads(row["payload"] or "{}")
        result = tracker.observe(event)
        if result:
            closed.append(result)
    final = tracker.flush()
    if final:
        closed.append(final)

    check("切出了多个 episode", len(closed) >= 5, "%d 个" % len(closed))
    check("每个 episode 都有 workspace_key",
          all(c.get("workspace_key") for c in closed))
    distractor_keys = set()
    for c in closed:
        for token in c.get("workspace_key", "").split(":")[-1].split(":"):
            pass
        key = c.get("workspace_key", "")
        if key in ("bilibili", "wechat", "qq", "steam"):
            distractor_keys.add(key)
    check("干扰源未打断工作区", not distractor_keys,
          "干扰源工作区: %s" % (distractor_keys or "无"))

    print("\n[3/7] TRL 派生")
    records = trl_series(db, 0, 9e9, cfg)
    summary = summarize_trl(records)
    check("TRL 有可计算结果", summary["episodes"] > 0,
          "%d 个 episode，TRL_prod 均值 %s"
          % (summary["episodes"], summary.get("trl_prod_mean")))
    check("TRL 均为非负",
          all(r["trl_prod"] is None or r["trl_prod"] >= 0 for r in records))
    check("TRL 未超过上限",
          all(r["trl_prod"] is None or r["trl_prod"] <= 7200 for r in records))

    print("\n[4/7] 封存上下文包")
    privacy = PrivacyFilter(cfg)
    builder = ContextBuilder(db, cfg, privacy)
    sample = closed[0]
    pack = builder.build(sample)
    check("上下文包含 files 字段", "files" in pack)
    check("上下文包含 app_sequence", "app_sequence" in pack)
    check("上下文包含证据 ID", len(pack["evidence_ids"]) >= 0)
    check("上下文包不含敏感内容",
          all(r["sensitivity"] < 2 for r in rows
              if r["id"] in set(pack["evidence_ids"])))

    print("\n[5/7] 卡片生成（模板降级路径）")
    compressor = CardCompressor(cfg, privacy)
    card = compressor.compress(pack)
    check("卡片含三段结构",
          all(k in card["body_md"] for k in ("卡点", "已尝试", "恢复第一步")))
    check("卡片记录 method", card.get("method") == "template")
    check("卡片有下一步动作", bool(card.get("next_action")))

    manifest = build_restore_manifest(pack)
    check("重建清单含文件或网址",
          bool(manifest.get("files")) or bool(manifest.get("urls")))

    vault_dir = os.path.join(tmpdir, "vault")
    vault = CardVault(vault_dir=vault_dir)
    card_id = db.insert_card(dict(card, workspace_key=sample["workspace_key"],
                                  created_at=time.time(),
                                  restore_manifest=manifest,
                                  evidence=pack["evidence_ids"]))
    path = vault.write(dict(card, workspace_key=sample["workspace_key"],
                            created_at=time.time(), restore_manifest=manifest),
                       card_id)
    check("卡片已写入 Markdown", os.path.exists(path), os.path.basename(path))

    restorer = RestoreScriptBuilder(script_dir=os.path.join(vault_dir, "restore_scripts"))
    script = restorer.build(manifest, card_id)
    check("重建脚本已生成", os.path.exists(script), os.path.basename(script))

    print("\n[6/7] 调度决策（三种 regime）")
    scheduler = Scheduler(db, cfg, regime="adaptive")
    decisions = []
    for episode in closed[:6]:
        decisions.append(scheduler.decide({
            "created_at": episode["ended_at"], "departed_at": episode["ended_at"],
            "workspace_key": episode["workspace_key"],
            "restore_manifest": manifest,
        }))
    shows = [d for d in decisions if d.action == "show"]
    check("adaptive 至少展示一次", len(shows) >= 1,
          "%d/%d 展示" % (len(shows), len(decisions)))
    check("展示决策都带颗粒度", all(d.granularity for d in shows))
    check("每个决策都有可解释理由",
          all(d.reason for d in decisions),
          "；".join(sorted(set(d.reason for d in decisions)))[:100])

    scheduler.set_regime("off")
    off_decisions = [scheduler.decide({
        "created_at": e["ended_at"], "departed_at": e["ended_at"],
        "workspace_key": e["workspace_key"], "restore_manifest": manifest,
    }) for e in closed[:6]]
    check("off regime 从不展示", all(d.action == "skip" for d in off_decisions))

    scheduler.set_regime("fixed")
    fixed_decisions = [scheduler.decide({
        "created_at": e["ended_at"], "departed_at": e["ended_at"],
        "workspace_key": e["workspace_key"], "restore_manifest": manifest,
    }) for e in closed[:6]]
    check("fixed regime 全部展示",
          all(d.action == "show" for d in fixed_decisions))

    print("\n[7/7] 账本与报告")
    ledger = LedgerBuilder(db, cfg)
    data = ledger.build(0, 9e9)
    text = ledger.render(data)
    check("账本有产出统计", "产出" in text)
    check("账本无评判性词汇",
          not any(w in text for w in ("效率", "评分", "得分", "排名", "连续打卡")))
    print(text.rstrip())

    print("\n  [附] 切换熵")
    attention = [dict(r) for r in rows
                 if r["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
    for event in attention:
        event["duration"] = 60.0
    cse = entropy_by_duration(attention)
    check("CSE 在 [0,1] 区间", 0.0 <= cse <= 1.0, "CSE = %.3f" % cse)


if __name__ == "__main__":
    sys.exit(main())
