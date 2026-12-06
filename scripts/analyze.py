"""实验分析脚本：把本地日志导出成论文可用的统计结果。

对应 `EXPERIMENTS.md` 的分析计划：
- RQ1：TRL 的描述统计 + 分布形态
- RQ2：封存质量（fidelity / 覆盖率 / 长度）
- RQ3：剂量-反应（提示次数 → TRL）
- RQ4：混合效应模型所需的逐 episode 长表

输出：
- `data/export/trl_records.csv`   逐 episode 的 TRL 长表
- `data/export/daily_stats.csv`   每日聚合
- `data/export/summary.json`      描述统计汇总

依赖：仅标准库（CSV 用 csv 模块，统计用 statistics）。
"""

from __future__ import print_function

import argparse
import csv
import json
import os
import statistics
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.config import get_config  # noqa: E402
from anchor.metrics.entropy import entropy_by_duration, switch_count  # noqa: E402
from anchor.metrics.joint import (  # noqa: E402
    anchor_trl_summary, joint_index_table, trl_multi_summary,
)
from anchor.metrics.trl import (  # noqa: E402
    find_goal_time, load_events, summarize_trl, trl_series,
)
from anchor.pipeline.ledger import nudge_stats  # noqa: E402
from anchor.pipeline.schema import FOCUS_CHANGE, WEB_VISIT  # noqa: E402
from anchor.storage.db import get_db  # noqa: E402

EXPORT_DIR = os.path.join(ROOT, "data", "export")


def _day_start(ts):
    return time.mktime(time.localtime(ts)[:3] + (0, 0, 0, 0, 0, -1))


def _iter_days(start_ts, end_ts):
    day = _day_start(start_ts)
    while day < end_ts:
        yield day, min(day + 86400, end_ts)
        day += 86400


def export_trl_records(db, cfg, start_ts, end_ts):
    """RQ1/RQ3/RQ4：逐 episode 的 TRL 长表。"""
    records = trl_series(db, start_ts, end_ts, cfg)
    rows = []
    for record in records:
        goal_ts = find_goal_time(db, record)
        t_goal = (goal_ts - record["departed_at"]) if goal_ts else None
        t_state = (record["trl_prod"] - t_goal
                   if (t_goal is not None and record["trl_prod"] is not None) else None)
        rows.append({
            "episode_id": record["episode_id"],
            "workspace_key": record["workspace_key"],
            "anchor_app": record["anchor_app"],
            "departed_at": record["departed_at"],
            "day": time.strftime("%Y-%m-%d", time.localtime(record["departed_at"])),
            "trl_prod": record["trl_prod"],
            "trl_return": record["trl_return"],
            "never_returned": int(record["never_returned"]),
            "capped": int(record["capped"]),
            "t_goal": t_goal,
            "t_state": t_state,
        })
    return rows


def export_anchor_records(db, start_ts, end_ts):
    """锚点长表：干预效应的直接证据。

    每行一个「离开→唤醒→产出」的完整周期，含精确 TRL。
    """
    rows = []
    for anchor in db.anchors_between(start_ts, end_ts):
        rows.append({
            "anchor_id": anchor["id"],
            "workspace_key": anchor["workspace_key"],
            "mode": anchor["mode"],
            "departed_at": anchor["departed_at"],
            "sealed_at": anchor["sealed_at"],
            "wake_at": anchor["wake_at"],
            "first_output_at": anchor["first_output_at"],
            "trl_exact": anchor["trl_exact"],
            "trl_total": anchor["trl_total"],
            "adopted": int(anchor["adopted"] or 0),
            "dismissed": int(anchor["dismissed"] or 0),
            "adopt_kind": anchor["adopt_kind"],
            "status": anchor["status"],
            "day": time.strftime("%Y-%m-%d", time.localtime(anchor["departed_at"])),
        })
    return rows


def export_llm_calls(db, start_ts, end_ts):
    """LLM 调用元信息表：误差分析的唯一数据源。

    只导出统计与结构，不导出明文内容（input_summary 已脱敏）。
    """
    rows = []
    for call in db.llm_calls(start_ts, end_ts):
        try:
            summary = json.loads(call["input_summary"] or "{}")
        except Exception:
            summary = {}
        try:
            fields = json.loads(call["parsed_fields"] or "{}")
        except Exception:
            fields = {}
        try:
            issues = json.loads(call["issues"] or "[]")
        except Exception:
            issues = []
        rows.append({
            "llm_call_id": call["id"],
            "ts": call["ts"],
            "day": time.strftime("%Y-%m-%d", time.localtime(call["ts"])),
            "card_id": call["card_id"],
            "workspace_key": call["workspace_key"],
            "mode": call["mode"],
            "model": call["model"],
            "prompt_version": call["prompt_version"],
            "latency_ms": call["latency_ms"],
            "ok": int(call["ok"] or 0),
            "degraded": int(call["degraded"] or 0),
            "degrade_reason": call["degrade_reason"],
            "fidelity": call["fidelity"],
            "accepted": int(call["accepted"] or 0),
            "dismissed": int(call["dismissed"] or 0),
            "issues": ";".join(issues),
            "input_chars": call["input_chars"],
            "input_n_files": summary.get("n_files"),
            "input_n_urls": summary.get("n_urls"),
            "input_n_evidence": summary.get("n_evidence"),
            "input_app_switches": summary.get("n_app_switches"),
            "field_current_point_len": len(fields.get("current_point") or ""),
            "field_next_step_len": len(fields.get("next_step") or ""),
            "field_tried_count": len(fields.get("tried") or []),
        })
    return rows


def export_card_funnel(db, start_ts, end_ts):
    """卡片漏斗：封存 → 呈现 → 采纳 / 忽略。

    每一环的转化率都是误差分析的入口：
    - 封存率低 → 采集或阈值有问题
    - 呈现率低 → 择时策略太保守
    - 采纳率低 → 卡片内容没用
    """
    cards = db.query(
        "SELECT * FROM cards WHERE created_at >= ? AND created_at < ?"
        " ORDER BY created_at ASC", (start_ts, end_ts))
    total = len(cards)
    shown = sum(1 for c in cards if c["shown_at"] is not None)
    accepted = sum(1 for c in cards if c["accepted_at"] is not None)
    dismissed = sum(1 for c in cards if c["dismissed_at"] is not None)
    degraded = sum(1 for c in cards if c["degraded"])
    latencies = [c["llm_latency_ms"] for c in cards
                 if c["llm_latency_ms"] is not None]
    fidelities = [c["fidelity"] for c in cards if c["fidelity"] is not None]

    rows = [{
        "cards": total,
        "shown": shown,
        "accepted": accepted,
        "dismissed": dismissed,
        "degraded": degraded,
        "show_rate": (shown / float(total)) if total else 0.0,
        "accept_rate": (accepted / float(total)) if total else 0.0,
        "dismiss_rate": (dismissed / float(total)) if total else 0.0,
        "degrade_rate": (degraded / float(total)) if total else 0.0,
        "llm_latency_median_ms": (statistics.median(latencies) if latencies else None),
        "llm_latency_p95_ms": (sorted(latencies)[int(len(latencies) * 0.95)]
                                if latencies else None),
        "fidelity_mean": (statistics.mean(fidelities) if fidelities else None),
    }]
    return rows


def export_daily(db, cfg, start_ts, end_ts):
    """每日聚合（RQ3 的自变量、RQ1 的分层描述）。"""
    rows = []
    for day_start, day_end in _iter_days(start_ts, end_ts):
        records = trl_series(db, day_start, day_end, cfg)
        if not records:
            continue
        summary = summarize_trl(records)
        multi = trl_multi_summary(records)
        events = load_events(db, day_start, day_end)
        attention = [e for e in events if e["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
        dose = nudge_stats(db, day_start, day_end)
        joint = joint_index_table(db, day_start, day_end, cfg)
        joint_row = joint[0] if joint else {}
        rows.append({
            "day": time.strftime("%Y-%m-%d", time.localtime(day_start)),
            "episodes": summary["episodes"],
            "trl_prod_mean": summary.get("trl_prod_mean"),
            "trl_prod_median": summary.get("trl_prod_median"),
            "trl_prod_p25": summary.get("trl_prod_p25"),
            "trl_prod_p75": summary.get("trl_prod_p75"),
            "trl_prod_trimmed_mean": multi["return"]["trl_prod"].get("trimmed_mean"),
            "return_rate": summary["return_rate"],
            "never_returned": summary["never_returned"],
            "switches": switch_count(attention),
            "cse": entropy_by_duration(attention),
            # --- 联合指标：高 CSE 需与产出密度一起看 ---
            "output_density": joint_row.get("output_density"),
            "cse_per_output": joint_row.get("cse_per_output"),
            "context_regime": joint_row.get("regime"),
            "nudges_shown": dose["shown"],
            "nudges_accepted": dose["accepted"],
            "nudges_dismissed": dose["dismissed"],
            "accept_rate": dose["accept_rate"],
        })
    return rows


def export_card_quality(db, start_ts, end_ts):
    """RQ2：封存质量。"""
    rows = db.query(
        "SELECT id, created_at, granularity, fidelity, confidence, body_md,"
        " next_action, restore_manifest FROM cards WHERE created_at >= ? AND created_at < ?"
        " ORDER BY created_at ASC", (start_ts, end_ts))
    out = []
    for row in rows:
        body = row["body_md"] or ""
        lines = [ln for ln in body.splitlines() if ln.strip()]
        try:
            manifest = json.loads(row["restore_manifest"] or "{}")
        except Exception:
            manifest = {}
        out.append({
            "card_id": row["id"],
            "created_at": row["created_at"],
            "day": time.strftime("%Y-%m-%d", time.localtime(row["created_at"])),
            "granularity": row["granularity"],
            "fidelity": row["fidelity"],
            "confidence": row["confidence"],
            "body_chars": len(body),
            "body_lines": len(lines),
            "has_three_fields": sum(
                1 for k in ("卡点", "已尝试", "恢复第一步") if k in body),
            "restore_files": len(manifest.get("files") or []),
            "restore_urls": len(manifest.get("urls") or []),
            "has_next_action": bool(row["next_action"]),
        })
    return out


def _desc(values):
    clean = [v for v in values if v is not None]
    if not clean:
        return {"n": 0}
    ordered = sorted(clean)
    result = {
        "n": len(clean),
        "mean": statistics.mean(clean),
        "median": statistics.median(clean),
        "stdev": (statistics.stdev(clean) if len(clean) > 1 else 0.0),
        "min": ordered[0],
        "max": ordered[-1],
    }
    for label, q in (("p25", 0.25), ("p75", 0.75)):
        index = min(len(ordered) - 1, int(len(ordered) * q))
        result[label] = ordered[index]
    return result


def build_summary(db, cfg, start_ts, end_ts, trl_rows, daily_rows, card_rows,
                  anchor_rows=None, llm_rows=None, funnel_rows=None):
    """RQ1–RQ4 的描述统计汇总。"""
    normal = [r["trl_prod"] for r in trl_rows
              if r["trl_prod"] is not None and not r["capped"]]
    t_goal = [r["t_goal"] for r in trl_rows if r["t_goal"] is not None]
    t_state = [r["t_state"] for r in trl_rows if r["t_state"] is not None]

    multi = trl_multi_summary(trl_rows)

    summary = {
        "window": {
            "start": time.strftime("%Y-%m-%d %H:%M", time.localtime(start_ts)),
            "end": time.strftime("%Y-%m-%d %H:%M", time.localtime(end_ts)),
            "days": len(daily_rows),
        },
        "RQ1_trl": {
            "all": _desc(normal),
            "return_rate": (len(normal) / float(len(trl_rows))) if trl_rows else 0.0,
            "never_returned": sum(r["never_returned"] for r in trl_rows),
            "capped": sum(r["capped"] for r in trl_rows),
            "episodes": len(trl_rows),
            "multi": multi,
            "note": ("均值易被长尾拉偏 —— 请以 median / trimmed_mean 为主，"
                     "并与 return_rate 成对解读"),
        },
        "TRL_decomposition": {
            "t_goal": _desc(t_goal),
            "t_state": _desc(t_state),
            "note": "T_goal=再激活目标；T_state=重建任务状态（Altmann & Trafton 2002）",
        },
        "RQ2_card_quality": {
            "cards": len(card_rows),
            "mean_fidelity": (statistics.mean(
                [r["fidelity"] for r in card_rows if r["fidelity"] is not None])
                if card_rows else None),
            "mean_body_chars": (statistics.mean(
                [r["body_chars"] for r in card_rows]) if card_rows else None),
            "all_have_next_action": all(r["has_next_action"] for r in card_rows)
            if card_rows else None,
            "all_three_fields": all(r["has_three_fields"] == 3 for r in card_rows)
            if card_rows else None,
            "mean_restore_files": (statistics.mean(
                [r["restore_files"] for r in card_rows]) if card_rows else None),
        },
        "RQ3_dose_response": {
            "days": len(daily_rows),
            "note": "混合效应模型输入：trl_prod ~ nudge_shown + (1|day)",
            "per_day": daily_rows,
        },
        "RQ4_multitasking": {
            "switches": _desc([r["switches"] for r in daily_rows]),
            "cse": _desc([r["cse"] for r in daily_rows]),
            "output_density": _desc([r["output_density"] for r in daily_rows
                                     if r.get("output_density") is not None]),
            "cse_per_output": _desc([r["cse_per_output"] for r in daily_rows
                                     if r.get("cse_per_output") is not None]),
            "regime_counts": _count_by(daily_rows, "context_regime"),
            "note": ("CSE 是状态变量而非好坏指标 —— 高 CSE 既可能是健康的并行工作，"
                     "也可能是卡住乱切。必须与 output_density / cse_per_output "
                     "一起解读（context_regime: stuck / parallel / focused）"),
        },
    }

    # --- 干预效应：锚点表（主） ---
    if anchor_rows is not None:
        summary["intervention_effect"] = anchor_trl_summary(
            db, start_ts, end_ts)
        summary["intervention_effect"]["note"] = (
            "trl_exact = 唤醒（切回）→ 首次产出，是干预效应的干净指标；"
            "trl_total = 离开 → 首次产出，与既有文献对齐")
        summary["intervention_effect"]["by_mode"] = _trl_by_mode(anchor_rows)

    # --- 卡片漏斗 ---
    if funnel_rows:
        summary["card_funnel"] = funnel_rows[0]

    # --- LLM 调用质量 ---
    if llm_rows:
        latencies = [r["latency_ms"] for r in llm_rows if r["latency_ms"] is not None]
        fidelities = [r["fidelity"] for r in llm_rows if r["fidelity"] is not None]
        summary["llm_quality"] = {
            "calls": len(llm_rows),
            "ok": sum(r["ok"] for r in llm_rows),
            "degraded": sum(r["degraded"] for r in llm_rows),
            "degrade_rate": (sum(r["degraded"] for r in llm_rows)
                             / float(len(llm_rows))) if llm_rows else None,
            "accepted": sum(r["accepted"] for r in llm_rows),
            "latency": _desc(latencies),
            "fidelity": _desc(fidelities),
            "issue_counts": _count_issues(llm_rows),
            "note": ("llm_calls 是误差分析的唯一数据源："
                     "对照 issue_counts 与 fidelity 就能定位是"
                     "「幻觉多、截断多，还是网络失败多」"),
        }

    # 剂量-反应：按提示次数分箱看 TRL
    buckets = {"0": [], "1-3": [], "4-7": [], "8+": []}
    for row in daily_rows:
        dose = row["nudges_shown"]
        if row["trl_prod_mean"] is None:
            continue
        if dose == 0:
            buckets["0"].append(row["trl_prod_mean"])
        elif dose <= 3:
            buckets["1-3"].append(row["trl_prod_mean"])
        elif dose <= 7:
            buckets["4-7"].append(row["trl_prod_mean"])
        else:
            buckets["8+"].append(row["trl_prod_mean"])
    summary["RQ3_dose_response"]["by_dose_bucket"] = {
        key: {"days": len(values), "mean_trl": (statistics.mean(values) if values else None)}
        for key, values in buckets.items()
    }
    return summary


def _count_by(rows, key):
    counts = {}
    for row in rows:
        value = row.get(key)
        if value is None:
            continue
        counts[value] = counts.get(value, 0) + 1
    return counts


def _trl_by_mode(anchor_rows):
    """按实验臂分组的 TRL（做 A0/A1/A2 对照的核心表）。"""
    groups = {}
    for row in anchor_rows:
        mode = row.get("mode") or "unknown"
        group = groups.setdefault(mode, {"exact": [], "total": [], "n": 0})
        group["n"] += 1
        if row.get("trl_exact") is not None:
            group["exact"].append(row["trl_exact"])
        if row.get("trl_total") is not None:
            group["total"].append(row["trl_total"])
    out = {}
    for mode, group in groups.items():
        out[mode] = {
            "n": group["n"],
            "trl_exact": _desc(group["exact"]),
            "trl_total": _desc(group["total"]),
        }
    return out


def _count_issues(llm_rows):
    counts = {}
    for row in llm_rows:
        raw = row.get("issues") or ""
        for issue in str(raw).split(";"):
            issue = issue.strip()
            if issue:
                counts[issue] = counts.get(issue, 0) + 1
    return counts


def write_csv(path, rows, fieldnames=None):
    if not rows:
        return path
    fieldnames = fieldnames or list(rows[0].keys())
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def main():
    parser = argparse.ArgumentParser(description="Anchor 实验分析导出")
    parser.add_argument("--days", type=int, default=14, help="回溯天数，默认 14")
    parser.add_argument("--db", default=None, help="数据库路径，默认 data/anchor.db")
    args = parser.parse_args()

    cfg = get_config()
    db = get_db() if not args.db else __import__(
        "anchor.storage.db", fromlist=["Database"]).Database(args.db)

    end_ts = time.time()
    start_ts = end_ts - args.days * 86400

    if not os.path.isdir(EXPORT_DIR):
        os.makedirs(EXPORT_DIR)

    # 补齐 episode（历史数据 / 导入日志场景）
    from anchor.pipeline.episode import EpisodeTracker

    tracker = EpisodeTracker(cfg, db=None)
    inserted = tracker.rebuild_from_events(db, start_ts, end_ts)
    if inserted:
        print("已从事件流重建 %d 个 episode" % len(inserted))

    trl_rows = export_trl_records(db, cfg, start_ts, end_ts)
    daily_rows = export_daily(db, cfg, start_ts, end_ts)
    card_rows = export_card_quality(db, start_ts, end_ts)
    anchor_rows = export_anchor_records(db, start_ts, end_ts)
    llm_rows = export_llm_calls(db, start_ts, end_ts)
    funnel_rows = export_card_funnel(db, start_ts, end_ts)
    summary = build_summary(db, cfg, start_ts, end_ts, trl_rows, daily_rows,
                            card_rows, anchor_rows, llm_rows, funnel_rows)

    write_csv(os.path.join(EXPORT_DIR, "trl_records.csv"), trl_rows)
    write_csv(os.path.join(EXPORT_DIR, "daily_stats.csv"), daily_rows)
    write_csv(os.path.join(EXPORT_DIR, "card_quality.csv"), card_rows)
    write_csv(os.path.join(EXPORT_DIR, "anchor_records.csv"), anchor_rows)
    write_csv(os.path.join(EXPORT_DIR, "llm_calls.csv"), llm_rows)
    write_csv(os.path.join(EXPORT_DIR, "card_funnel.csv"), funnel_rows)
    with open(os.path.join(EXPORT_DIR, "summary.json"), "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)

    print("已导出到 %s" % EXPORT_DIR)
    print("  trl_records.csv    %d 行" % len(trl_rows))
    print("  daily_stats.csv    %d 行" % len(daily_rows))
    print("  card_quality.csv   %d 行" % len(card_rows))
    print("  anchor_records.csv %d 行" % len(anchor_rows))
    print("  llm_calls.csv      %d 行" % len(llm_rows))
    print("  card_funnel.csv    %d 行" % len(funnel_rows))
    print("  summary.json")
    print()
    print(json.dumps(summary["RQ1_trl"], ensure_ascii=False, indent=2))

    if summary.get("intervention_effect"):
        print()
        print("[干预效应]")
        effect = summary["intervention_effect"]
        print("  锚点数: %d  已唤醒: %d  已产出: %d"
              % (effect["anchors"], effect["woken"], effect["completed"]))
        if effect["trl_exact"]["n"]:
            print("  trl_exact 中位数: %.0f 秒   均值: %.0f 秒"
                  % (effect["trl_exact"]["median"], effect["trl_exact"]["mean"]))
        if effect["trl_total"]["n"]:
            print("  trl_total 中位数: %.0f 秒   均值: %.0f 秒"
                  % (effect["trl_total"]["median"], effect["trl_total"]["mean"]))
        for mode, group in (effect.get("by_mode") or {}).items():
            print("  [%s] n=%d  trl_exact 中位 %s"
                  % (mode, group["n"],
                     ("%.0f 秒" % group["trl_exact"]["median"])
                     if group["trl_exact"]["n"] else "-"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
