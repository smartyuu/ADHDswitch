"""全流程演示：用**真实端点**跑一遍完整链路。

与 `llm_e2e.py`（假端点）的区别：这里打的是真实 API。
如果端点不可用，脚本会**明确告诉你每一步退化到了哪里**，而不是假装成功。

流程：
  1. 端点诊断
  2. 采集（合成数据模拟一天工作）
  3. Episode 切分
  4. 上下文包构造（脱敏）
  5. LLM 压缩 → 断点卡
  6. 语义判别（工作 vs 干扰）
  7. N2 择时决策
  8. 卡片落盘 + 重建脚本
  9. 指标与账本

用法：
    python scripts/full_flow.py                # 用环境变量里的端点
    python scripts/full_flow.py --llm-mode none   # 强制纯规则（不联网）
"""

from __future__ import print_function

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from anchor.config import get_config  # noqa: E402
from anchor.metrics.entropy import entropy_by_duration  # noqa: E402
from anchor.metrics.trl import load_events, summarize_trl, trl_series  # noqa: E402
from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.pipeline.episode import EpisodeTracker  # noqa: E402
from anchor.pipeline.judge import SemanticClassifier  # noqa: E402
from anchor.pipeline.ledger import LedgerBuilder  # noqa: E402
from anchor.pipeline.llm_client import LLMClient, LLMError  # noqa: E402
from anchor.pipeline.scheduler import Scheduler  # noqa: E402
from anchor.pipeline.schema import FOCUS_CHANGE, WEB_VISIT  # noqa: E402
from anchor.pipeline.seal import ContextBuilder, build_restore_manifest  # noqa: E402
from anchor.storage.db import Database  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402
from anchor.storage.vault import CardVault, RestoreScriptBuilder  # noqa: E402

HR = "─" * 68


def step(n, title):
    print("\n%s\n[%d] %s\n%s" % (HR, n, title, HR))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--llm-mode", default=None,
                        choices=["none", "cloud", "local"],
                        help="强制指定 LLM 模式，默认用配置文件")
    parser.add_argument("--keep", action="store_true",
                        help="保留临时目录（调试用）")
    args = parser.parse_args()

    cfg = get_config()
    if args.llm_mode:
        cfg.set_path("seal.llm_mode", args.llm_mode)
        cfg.set_path("judge.llm_mode", args.llm_mode)
    if cfg.get_path("seal.llm_mode") in ("cloud", "local"):
        cfg.set_path("privacy.allow_upload", True)

    client = LLMClient(cfg)
    llm_ok = False

    # ------------------------------------------------------------------
    step(1, "端点诊断")
    print("  base url : %s" % (client.base_url or "(未配置)"))
    print("  model    : %s" % client.model)
    print("  key      : %s" % ("已配置" if client.api_key else "缺失"))
    print("  seal 模式: %s   judge 模式: %s"
          % (cfg.get_path("seal.llm_mode"), cfg.get_path("judge.llm_mode")))
    models = client.list_models()
    print("  可用模型 : %s" % (", ".join(models) if models else "(拿不到)"))
    if client.available:
        try:
            text = client.complete("回复两个字：可用", max_tokens=16)
            print("  推理     : ✓ %s" % text[:40])
            llm_ok = True
        except LLMError as exc:
            print("  推理     : ✗ %s" % exc)
            print("             → 本次运行将全程降级为规则路径")
    else:
        print("  推理     : 跳过（未配置端点）")

    tmpdir = tempfile.mkdtemp(prefix="anchor_full_")
    try:
        run_pipeline(cfg, tmpdir, llm_ok)
    finally:
        if args.keep:
            print("\n临时目录保留在: %s" % tmpdir)
        else:
            shutil.rmtree(tmpdir, ignore_errors=True)

    print("\n%s" % HR)
    print("全流程演示结束")
    return 0


def run_pipeline(cfg, tmpdir, llm_ok):
    db = Database(os.path.join(tmpdir, "full.db"))

    # ------------------------------------------------------------------
    step(2, "采集（合成数据模拟一天知识工作）")
    import simulate

    count = simulate.simulate(db, hours=8, seed=42, chaos_prob=0.3)
    rows = db.events_between(0, 9e9)
    kinds = {}
    for row in rows:
        kinds[row["kind"]] = kinds.get(row["kind"], 0) + 1
    print("  采集到 %d 条事件" % count)
    for kind, n in sorted(kinds.items(), key=lambda x: -x[1]):
        print("    %-14s %d" % (kind, n))

    # ------------------------------------------------------------------
    step(3, "Episode 切分（工作区归属）")
    tracker = EpisodeTracker(cfg=cfg, db=None)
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
    workspaces = sorted(set(c["workspace_key"] for c in closed))
    print("  切出 %d 个 episode，覆盖 %d 个工作区" % (len(closed), len(workspaces)))
    for key in workspaces[:6]:
        print("    - %s" % key)

    # ------------------------------------------------------------------
    step(4, "指标派生（TRL 与切换熵）")
    episodes = []
    for episode in closed:
        episode_id = db.insert_episode(
            episode["workspace_key"], episode["started_at"], episode["ended_at"],
            anchor_app=episode["app"], exit_reason=episode["exit_reason"],
            productive_events=episode["productive"])
        episode["id"] = episode_id
        episodes.append(episode)

    records = trl_series(db, 0, 9e9, cfg)
    summary = summarize_trl(records)
    print("  episode 数     : %d" % summary["episodes"])
    print("  已返回         : %d (%.0f%%)"
          % (summary["returned"], summary["return_rate"] * 100))
    if summary.get("trl_prod_mean"):
        print("  TRL_prod 均值  : %.0f 秒" % summary["trl_prod_mean"])
        print("  TRL_prod 中位  : %.0f 秒" % summary["trl_prod_median"])
        print("  TRL 四分位     : %.0f ~ %.0f 秒"
              % (summary["trl_prod_p25"], summary["trl_prod_p75"]))
    attention = [dict(r) for r in rows if r["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
    for event in attention:
        event["duration"] = 60.0
    print("  归一化切换熵   : %.3f" % entropy_by_duration(attention))

    # ------------------------------------------------------------------
    step(5, "N1 封存：上下文包构造（脱敏后）")
    privacy = PrivacyFilter(cfg)
    builder = ContextBuilder(db, cfg, privacy)
    sample = max(episodes, key=lambda e: e.get("productive", 0))
    pack = builder.build(sample)
    print("  工作区         : %s" % pack["episode"]["workspace_key"])
    print("  上下文包含     : files=%d git=%s web=%d voice=%d evidence=%d"
          % (len(pack["files"]), bool(pack["git"]), len(pack["web"]),
             len(pack["voice_notes"]), len(pack["evidence_ids"])))
    print("  最近文件       : %s"
          % (pack["files"][0]["path"] if pack["files"] else "(无)"))
    print("  应用切换序列   : %s"
          % " → ".join(s["app"] for s in pack["app_sequence"][:6]))

    # ------------------------------------------------------------------
    step(6, "N1 压缩：生成断点卡")
    compressor = CardCompressor(cfg, privacy)
    card = compressor.compress(pack)
    print("  生成方式       : %s" % card.get("method"))
    print("  保真度         : %s" % card.get("fidelity"))
    print("  卡片正文:")
    for line in (card.get("body_md") or "").splitlines():
        print("    %s" % line)
    if card.get("method") == "template":
        print("  （LLM 不可用或校验未通过 → 已降级为模板卡）")

    # ------------------------------------------------------------------
    step(7, "N2 语义判别：工作 vs 干扰")
    judge = SemanticClassifier(cfg, privacy=privacy)
    work_events = [{"ts": 1, "app": "chrome",
                    "window_title": "Python sqlite WAL - Stack Overflow",
                    "url": "https://stackoverflow.com/q/1234"}]
    fun_events = [{"ts": 2, "app": "bilibili",
                   "window_title": "【纪录片】深海 5 集", "url": None}]
    for label, events in (("查技术文档", work_events), ("刷视频", fun_events)):
        verdict = judge.judge_activity(events)
        print("  %-10s → %-12s (来源 %s)" % (label, verdict["verdict"],
                                          verdict["source"]))
        if verdict.get("reason"):
            print("             理由: %s" % verdict["reason"][:70])

    # ------------------------------------------------------------------
    step(8, "N2 择时决策（三种 regime 对照）")
    manifest = build_restore_manifest(pack)
    scheduler = Scheduler(db, cfg, regime="adaptive")
    print("  重建清单       : %d 个文件, %d 个网址"
          % (len(manifest.get("files") or []), len(manifest.get("urls") or [])))
    for regime in ("off", "fixed", "adaptive"):
        scheduler.set_regime(regime)
        decisions = []
        for episode in episodes[:8]:
            decisions.append(scheduler.decide({
                "created_at": episode["ended_at"],
                "departed_at": episode["ended_at"],
                "workspace_key": episode["workspace_key"],
                "restore_manifest": manifest,
            }))
        shows = [d for d in decisions if d.action == "show"]
        print("  %-9s → 展示 %d/%d" % (regime, len(shows), len(decisions)))
        for decision in shows[:2]:
            print("             颗粒度 %-12s 理由 %s"
                  % (decision.granularity, decision.reason))

    # ------------------------------------------------------------------
    step(9, "卡片落盘 + N3 重建脚本")
    card.update({
        "workspace_key": sample["workspace_key"],
        "created_at": time.time(),
        "restore_manifest": manifest,
        "evidence": pack["evidence_ids"],
    })
    card_id = db.insert_card(card)
    vault = CardVault(vault_dir=os.path.join(tmpdir, "vault"))
    card_path = vault.write(card, card_id)
    restorer = RestoreScriptBuilder(
        script_dir=os.path.join(tmpdir, "vault", "restore_scripts"))
    script = restorer.build(manifest, card_id)
    print("  卡片 ID        : %s" % card_id)
    print("  Markdown 卡片  : %s" % os.path.basename(card_path))
    print("  重建脚本       : %s" % os.path.basename(script))
    with open(card_path, "r", encoding="utf-8") as handle:
        for line in handle.read().splitlines()[:16]:
            print("    %s" % line)

    # ------------------------------------------------------------------
    step(10, "N4 产出账本")
    ledger = LedgerBuilder(db, cfg)
    data = ledger.build(0, 9e9)
    print(ledger.render(data))


if __name__ == "__main__":
    sys.exit(main())
