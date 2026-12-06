"""研究级数据导出（误差分析用）。

规格要求：
- TRL 补充细粒度指标：**中位数 / 均值 / 截尾均值**（均值极易被长中断拉偏）
- CSE 结合「有效产出」解读：高 CSE 既可能是多线跳转，也可能是卡住乱切
  → 导出时把 **CSE + 单位时间产出事件数** 放在一起
- 完整留存调用元信息：prompt_version、脱敏输入摘要、原始输出、耗时、采纳状态
  → 这是做 Error Analysis 的唯一数据源

导出三种格式：
    CSV   —— 给 pandas / Excel 直接分析
    JSONL —— 给脚本处理
    MD    —— 给人看（贴进实验报告）

用法：
    python scripts/export_data.py --out data/export
    python scripts/export_data.py --out data/export --day 2026-12-06
"""

from __future__ import print_function

import argparse
import csv
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.metrics.joint import (  # noqa: E402
    anchor_trl_summary, describe, joint_context_metrics, trl_multi_summary,
)
from anchor.storage.db import Database  # noqa: E402

HR = "─" * 70


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="data/export", help="导出目录")
    parser.add_argument("--day", default=None, help="YYYY-MM-DD，默认全部")
    parser.add_argument("--db", default=None, help="数据库路径")
    args = parser.parse_args()

    db_path = args.db or _default_db()
    db = Database(db_path)

    if args.day:
        start, end = _day_range(args.day)
        label = args.day
    else:
        start, end = 0.0, time.time() + 1
        label = "all"

    out_dir = os.path.join(ROOT, args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    print(HR)
    print("数据导出 · %s" % label)
    print(HR)
    print("数据库: %s" % db_path)
    print("输出到: %s\n" % out_dir)

    stats = export_all(db, start, end, out_dir)

    print("导出完成：")
    for name, count in stats.items():
        print("  %-28s %d 行" % (name, count))

    # 打印统计摘要（人可直接看）
    print("\n" + HR)
    print("指标摘要（口径说明）")
    print(HR)
    print(summary_text(db, start, end))
    return 0


# --------------------------------------------------------------------------
def _default_db():
    from anchor.config import DATA_DIR

    return os.path.join(DATA_DIR, "anchor.db")


def _day_range(day):
    import datetime

    d = datetime.datetime.strptime(day, "%Y-%m-%d")
    start = d.timestamp()
    end = start + 86400
    return start, end


# --------------------------------------------------------------------------
def export_all(db, start, end, out_dir):
    stats = {}

    # 1) 锚点（含 TRL 细粒度）
    anchors = db.anchors_between(start, end)
    rows = []
    for a in anchors:
        rows.append({
            "anchor_id": a["id"],
            "workspace_key": a["workspace_key"],
            "episode_id": a["episode_id"],
            "mode": a["mode"],
            "departed_at": a["departed_at"],
            "sealed_at": a["sealed_at"],
            "card_id": a["card_id"],
            "wake_at": a["wake_at"],
            "shown_at": a["shown_at"],
            "first_output_at": a["first_output_at"],
            "trl_exact_sec": a["trl_exact"],
            "trl_total_sec": a["trl_total"],
            "adopted": a["adopted"],
            "dismissed": a["dismissed"],
            "adopt_kind": a["adopt_kind"],
            "status": a["status"],
        })
    _write_csv(os.path.join(out_dir, "anchors.csv"), rows)
    _write_jsonl(os.path.join(out_dir, "anchors.jsonl"), rows)
    stats["anchors.csv"] = len(rows)

    # 2) LLM 调用元信息（误差分析主数据源）
    calls = db.llm_calls_between(start, end)
    call_rows = []
    for c in calls:
        call_rows.append({
            "call_id": c["id"],
            "ts": c["ts"],
            "card_id": c["card_id"],
            "workspace_key": c["workspace_key"],
            "mode": c["mode"],
            "model": c["model"],
            "prompt_version": c["prompt_version"],
            "input_chars": c["input_chars"],
            "input_summary": c["input_summary"],
            "raw_output": c["raw_output"],
            "parsed_fields": c["parsed_fields"],
            "latency_ms": c["latency_ms"],
            "ok": c["ok"],
            "degraded": c["degraded"],
            "degrade_reason": c["degrade_reason"],
            "issues": c["issues"],
            "fidelity": c["fidelity"],
            "accepted": c["accepted"],
            "dismissed": c["dismissed"],
        })
    _write_csv(os.path.join(out_dir, "llm_calls.csv"), call_rows)
    _write_jsonl(os.path.join(out_dir, "llm_calls.jsonl"), call_rows)
    stats["llm_calls.csv"] = len(call_rows)

    # 3) 卡片
    cards = db.cards_between(start, end)
    card_rows = []
    for c in cards:
        card_rows.append({
            "card_id": c["id"],
            "created_at": c["created_at"],
            "workspace_key": c["workspace_key"],
            "granularity": c["granularity"],
            "method": c["method"],
            "prompt_version": c["prompt_version"],
            "degraded": c["degraded"],
            "degrade_reason": c["degrade_reason"],
            "fidelity": c["fidelity"],
            "confidence": c["confidence"],
            "body_md": c["body_md"],
            "next_action": c["next_action"],
            "shown_at": c["shown_at"],
            "accepted_at": c["accepted_at"],
            "dismissed_at": c["dismissed_at"],
            "trl_exact_sec": c["trl_exact"],
            "adopt_kind": c["adopt_kind"],
            "issues": c["issues"],
            "llm_latency_ms": c["llm_latency_ms"],
        })
    _write_csv(os.path.join(out_dir, "cards.csv"), card_rows)
    _write_jsonl(os.path.join(out_dir, "cards.jsonl"), card_rows)
    stats["cards.csv"] = len(card_rows)

    # 4) episode
    episodes = db.episodes_between(start, end)
    ep_rows = []
    for e in episodes:
        ep_rows.append({
            "episode_id": e["id"],
            "workspace_key": e["workspace_key"],
            "started_at": e["started_at"],
            "ended_at": e["ended_at"],
            "duration_sec": (e["ended_at"] - e["started_at"])
            if e["ended_at"] else None,
            "anchor_app": e["anchor_app"],
            "task_label": e["task_label"],
            "exit_reason": e["exit_reason"],
            "productive_events": e["productive_events"],
            "sealed_card_id": e["sealed_card_id"],
        })
    _write_csv(os.path.join(out_dir, "episodes.csv"), ep_rows)
    stats["episodes.csv"] = len(ep_rows)

    # 5) 指标汇总（JSON）
    metrics = build_metrics(db, start, end)
    path = os.path.join(out_dir, "metrics.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(metrics, handle, ensure_ascii=False, indent=2)
    stats["metrics.json"] = 1

    # 6) 人读的 MD
    path = os.path.join(out_dir, "summary.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(summary_text(db, start, end))
    stats["summary.md"] = 1

    return stats


# --------------------------------------------------------------------------
def build_metrics(db, start, end):
    """汇总指标（带口径说明）。"""
    joint = joint_context_metrics(db, start, end)
    effect = anchor_trl_summary(db, start, end)
    records = db.trl_records_between(start, end)
    multi = trl_multi_summary(records)

    return {
        "range": {"start": start, "end": end},
        "trl": {
            "multi": multi,
            "anchor": effect,
            "note": ("均值易被长中断拉偏 —— 请以 median / trimmed_mean 为主。"
                     "trl_exact 是干预效应的主指标。"),
        },
        "context": {
            "cse": joint["cse"],
            "output_density": joint["output_density"],
            "cse_per_output": joint["cse_per_output"],
            "regime": joint["regime"],
            "note": ("CSE 必须与产出密度一起看："
                     "高 CSE + 高产出 = 多线并行（健康）；"
                     "高 CSE + 低产出 = 卡住乱切（问题）。"),
        },
    }


def summary_text(db, start, end):
    """人读的摘要。"""
    lines = []
    lines.append("# Anchor 指标摘要")
    lines.append("")
    lines.append("生成时间：%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    lines.append("")

    # --- TRL ---
    effect = anchor_trl_summary(db, start, end)
    lines.append("## 一、TRL（任务重启延迟）")
    lines.append("")
    lines.append("### 1.1 已返回 episode 的 TRL 分布")
    lines.append("")
    lines.append("| 口径 | n | 中位数 | 均值 | 截尾均值 | p25 | p75 |")
    lines.append("|---|---|---|---|---|---|---|")
    for label, key in (("TRL_prod（离开→产出）", "trl_prod"),
                        ("TRL_return（返回→产出）", "trl_return")):
        block = effect.get(key) or {}
        if not block or not block.get("n"):
            continue
        lines.append("| %s | %d | %s | %s | %s | %s | %s |" % (
            label, block["n"], _sec(block.get("median")),
            _sec(block.get("mean")), _sec(block.get("trimmed_mean")),
            _sec(block.get("p25")), _sec(block.get("p75"))))
    lines.append("")
    lines.append("> **口径说明**：均值极易被长中断拉偏（一次挂机 2 小时就能把"
                 "均值抬高一倍），**请以中位数与截尾均值为主**。")
    lines.append("")

    lines.append("### 1.2 干预效应（精确 TRL）")
    lines.append("")
    lines.append("- 锚点数：%d ｜ 唤醒：%d ｜ 产出：%d ｜ 采纳：%d ｜ 忽略：%d"
                 % (effect["anchors"], effect["woken"], effect["completed"],
                    effect["adopted"], effect["dismissed"]))
    trl_exact = effect.get("trl_exact") or {}
    if trl_exact.get("n"):
        lines.append("- **trl_exact**（唤醒→产出）：中位数 %s ｜ 均值 %s ｜ "
                     "截尾均值 %s"
                     % (_sec(trl_exact.get("median")),
                        _sec(trl_exact.get("mean")),
                        _sec(trl_exact.get("trimmed_mean"))))
    trl_total = effect.get("trl_total") or {}
    if trl_total.get("n"):
        lines.append("- **trl_total**（离开→产出）：中位数 %s"
                     % _sec(trl_total.get("median")))
    if effect.get("adopt_rate") is not None:
        lines.append("- 采纳率：%.0f%%" % (effect["adopt_rate"] * 100))
    lines.append("")

    # --- CSE ---
    joint = joint_context_metrics(db, start, end)
    lines.append("## 二、CSE 与有效产出（联合解读）")
    lines.append("")
    lines.append("| 指标 | 值 |")
    lines.append("|---|---|")
    lines.append("| 归一化切换熵 CSE | %.3f |" % joint["cse"])
    lines.append("| 产出密度（次/小时） | %.2f |" % joint["output_density"])
    lines.append("| CSE / 产出密度 | %.4f |" % joint["cse_per_output"])
    lines.append("| 判读 | %s |" % _regime_text(joint["regime"]))
    lines.append("")
    lines.append("> **口径说明**：高 CSE 单独看**没有解释力** ——")
    lines.append("> 它既可能代表健康的「多线并行推进」，也可能代表「卡住乱切」。")
    lines.append("> 必须结合单位时间产出事件数一起看：")
    lines.append("> - 高 CSE + **高**产出 → 多线并行（正常）")
    lines.append("> - 高 CSE + **低**产出 → 卡住乱切（需要干预）")
    lines.append("")

    # --- LLM 质量 ---
    calls = db.llm_calls_between(start, end)
    if calls:
        lines.append("## 三、卡片生成质量（误差分析）")
        lines.append("")
        degraded = [c for c in calls if c["degraded"]]
        ok = [c for c in calls if c["ok"]]
        latencies = [c["latency_ms"] for c in calls if c["latency_ms"]]
        fidelities = [c["fidelity"] for c in calls
                      if c["fidelity"] is not None]
        lines.append("- LLM 调用：%d 次（成功 %d ｜ 降级 %d）"
                     % (len(calls), len(ok), len(degraded)))
        if latencies:
            lines.append("- 耗时：中位数 %dms ｜ 均值 %dms"
                         % (sorted(latencies)[len(latencies) // 2],
                            int(sum(latencies) / len(latencies))))
        if fidelities:
            lines.append("- 溯源保真度：中位数 %.2f"
                         % sorted(fidelities)[len(fidelities) // 2])
        reasons = {}
        for c in degraded:
            key = c["degrade_reason"] or "unknown"
            reasons[key] = reasons.get(key, 0) + 1
        if reasons:
            lines.append("- 降级原因分布：%s"
                         % " ｜ ".join("%s=%d" % (k, v)
                                      for k, v in sorted(reasons.items())))
        lines.append("")
        lines.append("> 逐条原始输出见 `llm_calls.csv`（含 prompt_version、"
                     "脱敏输入摘要、原始输出、耗时、采纳状态）。")
        lines.append("")

    return "\n".join(lines)


def _regime_text(regime):
    return {
        "stuck": "卡住乱切（高熵 + 低产出）—— 需要干预",
        "parallel": "多线并行（高熵 + 高产出）—— 正常",
        "focused": "专注（低熵）—— 正常",
    }.get(regime, regime)


def _sec(value):
    if value is None:
        return "—"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    if value < 60:
        return "%.1fs" % value
    if value < 3600:
        return "%.1fmin" % (value / 60.0)
    return "%.2fh" % (value / 3600.0)


def _write_csv(path, rows):
    if not rows:
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write("")
        return
    fieldnames = list(rows[0].keys())
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _write_jsonl(path, rows):
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    sys.exit(main())
