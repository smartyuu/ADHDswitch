"""S1 决策助手：按 ROADMAP P3 退出标准自动判定下一步。

**不替用户做判断** —— 只把预设标准算清楚，把结论摆出来。
（判断「是否更焦虑」这类主观标准仍是人的事，脚本只给数据。）

用法：
    python scripts/s1_decide.py
    python scripts/s1_decide.py --export-dir data/s1_final
    python scripts/s1_decide.py --manual data/s1_manual_trl.csv
"""

from __future__ import print_function

import argparse
import csv
import json
import os
import statistics
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

HR = "=" * 72


def _load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _desc(values):
    clean = [v for v in values if v is not None]
    if not clean:
        return {"n": 0}
    ordered = sorted(clean)
    out = {
        "n": len(clean),
        "mean": statistics.mean(clean),
        "median": statistics.median(ordered),
        "min": ordered[0],
        "max": ordered[-1],
    }
    # 截尾均值（去上下各 10%）—— 抗长尾
    if len(ordered) >= 5:
        k = int(len(ordered) * 0.1)
        trimmed = ordered[k:len(ordered) - k] or ordered
        out["trimmed_mean"] = statistics.mean(trimmed)
    else:
        out["trimmed_mean"] = out["mean"]
    return out


def collect_by_arm(export_dir):
    """从 anchor_records.csv 汇总各臂的 trl_exact 与提示剂量。"""
    path = os.path.join(export_dir, "anchor_records.csv")
    if not os.path.exists(path):
        return None
    arms = {}
    with open(path, encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            mode = row.get("mode") or "unknown"
            group = arms.setdefault(mode, {"exact": [], "total": [],
                                           "adopted": 0, "dismissed": 0, "n": 0})
            group["n"] += 1
            for key, src in (("exact", "trl_exact"), ("total", "trl_total")):
                raw = row.get(src)
                if raw:
                    try:
                        group[key].append(float(raw))
                    except ValueError:
                        pass
            if row.get("adopted") in ("1", "True", "true"):
                group["adopted"] += 1
            if row.get("dismissed") in ("1", "True", "true"):
                group["dismissed"] += 1
    return arms


def daily_dose(export_dir):
    """从 daily_stats.csv 取每臂的平均提示次数。"""
    path = os.path.join(export_dir, "daily_stats.csv")
    if not os.path.exists(path):
        return {}
    rows = list(csv.DictReader(open(path, encoding="utf-8-sig")))
    if not rows:
        return {}
    # daily_stats 没有 arm 列 —— 用 anchors 的 departed_at 日期与 arm 对齐
    anchors = os.path.join(export_dir, "anchor_records.csv")
    day_to_arm = {}
    if os.path.exists(anchors):
        for row in csv.DictReader(open(anchors, encoding="utf-8-sig")):
            if row.get("day"):
                day_to_arm[row["day"]] = row.get("mode")
    buckets = {}
    for row in rows:
        arm = day_to_arm.get(row.get("day"))
        if not arm:
            continue
        raw = row.get("nudges_shown")
        if not raw:
            continue
        buckets.setdefault(arm, []).append(float(raw))
    return {arm: {"days": len(v), "mean_nudges": statistics.mean(v)}
            for arm, v in buckets.items()}


def manual_correlation(manual_path, export_dir):
    """TRL 派生值 vs 人工计时的相关系数（效标效度）。"""
    if not os.path.exists(manual_path):
        return None
    rows = list(csv.DictReader(open(manual_path, encoding="utf-8-sig")))
    pairs = []
    for row in rows:
        raw_auto = row.get("trl_prod_sec")
        raw_manual = row.get("manual_trl_minutes")
        if not raw_auto or not raw_manual:
            continue
        try:
            auto = float(raw_auto) / 60.0
            manual = float(raw_manual)
        except ValueError:
            continue
        pairs.append((auto, manual))
    if len(pairs) < 3:
        return {"n": len(pairs), "r": None,
                "note": "样本太少，至少要 3 对才能算相关系数"}
    auto_vals = [p[0] for p in pairs]
    manual_vals = [p[1] for p in pairs]
    try:
        r = statistics.correlation(auto_vals, manual_vals)
    except statistics.StatisticsError:
        r = None
    return {"n": len(pairs), "r": r,
            "auto": _desc(auto_vals), "manual": _desc(manual_vals),
            "note": ("目标 r ≥ 0.6（ROADMAP P0 退出标准）"
                     if r is not None else "方差为零，无法计算")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export-dir", default=os.path.join("data", "s1_final"))
    parser.add_argument("--manual", default=os.path.join("data", "s1_manual_trl.csv"))
    parser.add_argument("--log", default=os.path.join("data", "s1_daily_log.csv"))
    args = parser.parse_args()

    export_dir = os.path.join(ROOT, args.export_dir)
    summary_path = os.path.join(export_dir, "summary.json")

    print(HR)
    print("S1 决策助手 · 依据 ROADMAP P3 退出标准")
    print(HR)

    arms = collect_by_arm(export_dir)
    dose = daily_dose(export_dir)

    if not arms:
        print("\n[!] 找不到 %s" % os.path.join(export_dir, "anchor_records.csv"))
        print("    先跑：python -m anchor.cli export --out %s"
              % args.export_dir)
        return 1

    print("\n【1】各臂的精确 TRL（干预效应主指标）")
    print("  %-14s %5s %10s %10s %10s %8s"
          % ("臂", "n", "中位数", "均值", "截尾均值", "采纳"))
    for arm in sorted(arms):
        group = arms[arm]
        stats = _desc(group["exact"])
        median = ("%.1fs" % stats["median"]) if stats["n"] else "-"
        mean = ("%.1fs" % stats["mean"]) if stats["n"] else "-"
        trimmed = ("%.1fs" % stats["trimmed_mean"]) if stats["n"] else "-"
        print("  %-14s %5d %10s %10s %10s %8s"
              % (arm, group["n"], median, mean, trimmed,
                 "%d/%d" % (group["adopted"], group["n"])))

    print("\n【2】提示剂量（每臂平均提示次数/天）")
    for arm in sorted(dose):
        print("  %-14s %d 天  平均 %.1f 次/天"
              % (arm, dose[arm]["days"], dose[arm]["mean_nudges"]))

    # --- 核心判定 ---
    print("\n【3】主判定：A2 相对 A0 的 TRL_prod 相对下降")
    baseline = _pick_arm(arms, ("off", "baseline", "a0", "unknown"))
    adaptive = _pick_arm(arms, ("adaptive", "adaptive_card", "a2"))

    verdict = None
    if baseline and adaptive:
        base_stats = _desc(baseline["exact"])
        adap_stats = _desc(adaptive["exact"])
        if base_stats["n"] and adap_stats["n"]:
            # 用中位数（抗长尾）作为主判据
            base_med = base_stats["median"]
            adap_med = adap_stats["median"]
            drop = ((base_med - adap_med) / base_med * 100.0
                    if base_med else 0.0)
            print("  A0 (基线) 中位数 : %.1f 秒  (n=%d)"
                  % (base_med, base_stats["n"]))
            print("  A2 (自适应) 中位数: %.1f 秒  (n=%d)"
                  % (adap_med, adap_stats["n"]))
            print("  相对下降          : %.1f%%" % drop)

            a2_dose = dose.get(adaptive[0], {}).get("mean_nudges")
            a1_dose = None
            fixed = _pick_arm(arms, ("fixed", "a1"))
            if fixed:
                a1_dose = dose.get(fixed[0], {}).get("mean_nudges")
            if a1_dose is not None and a2_dose is not None:
                less_or_equal = a2_dose <= a1_dose
                print("  A1 提示次数       : %.1f 次/天" % a1_dose)
                print("  A2 提示次数       : %.1f 次/天" % a2_dose)
                print("  A2 ≤ A1           : %s" % ("是" if less_or_equal else "否"))
            else:
                less_or_equal = None
                print("  提示次数          : （数据不足，无法比较 A2 ≤ A1）")

            print()
            if drop >= 20.0:
                if less_or_equal is False:
                    print("  ==> 部分满足：下降 ≥ 20%，但 A2 提示次数 > A1")
                    print("      → 需延长一轮，确认「同等收益、更少打扰」")
                    verdict = "extend"
                else:
                    print("  ==> 满足主标准：下降 ≥ 20%% 且 A2 提示次数 ≤ A1")
                    print("      → 主线成立，推进 S2 实验室准备")
                    verdict = "proceed"
            elif drop >= 10.0:
                print("  ==> 落在 10%%–20%% 区间")
                print("      → 延长一轮交替（再 10 天）确认效应量后再定 S2 样本量")
                verdict = "extend"
            else:
                print("  ==> 下降 < 10%%")
                print("      → 暂停调参。先复查 (a) 卡片有用率 (b) 指标效标 "
                      "(c) 择时逻辑")
                print("      → 仍无效应则转向 ROADMAP P3 备选 A / B / C")
                verdict = "pivot"
        else:
            print("  数据不足（A0 n=%d，A2 n=%d）"
                  % (base_stats["n"], adap_stats["n"]))
    else:
        print("  未能识别 A0 / A2 臂（anchors.mode 字段值：%s）"
              % ", ".join(sorted(arms)))

    # --- 效标效度 ---
    print("\n【4】效标效度：派生 TRL vs 人工计时")
    corr = manual_correlation(os.path.join(ROOT, args.manual), export_dir)
    if corr:
        if corr.get("r") is None:
            print("  n=%d  r 无法计算（%s）" % (corr["n"], corr.get("note", "")))
        else:
            print("  n=%d  r = %.3f   （目标 r ≥ 0.6）"
                  % (corr["n"], corr["r"]))
            if corr["r"] < 0.6:
                print("  ==> 效标效度不足：先改指标定义，"
                      "**不要**据此推进 S2（ROADMAP P0 退出标准）")
        if corr.get("auto"):
            print("  派生值(分): 中位 %.1f ｜ 人工值(分): 中位 %.1f"
                  % (corr["auto"]["median"], corr["manual"]["median"]))
    else:
        print("  （还没有 %s 的数据，每周做 10 个 episode）" % args.manual)

    # --- 主观打扰感 ---
    print("\n【5】主观打扰感（按臂，来自每日日志）")
    log_path = os.path.join(ROOT, args.log)
    if os.path.exists(log_path):
        buckets = {}
        for row in csv.DictReader(open(log_path, encoding="utf-8-sig")):
            arm = (row.get("arm") or "").strip()
            raw = (row.get("disturb_score") or "").strip()
            if not arm or not raw:
                continue
            try:
                buckets.setdefault(arm, []).append(float(raw))
            except ValueError:
                continue
        if buckets:
            for arm in sorted(buckets):
                vals = buckets[arm]
                print("  %-10s n=%-3d 平均 %.2f 分  (值: %s)"
                      % (arm, len(vals), statistics.mean(vals),
                         ", ".join("%.0f" % v for v in vals)))
            print("  提示：ROADMAP 底线是「主观被打扰 ≤ 3/5」")
            print("        若某臂明显升高，即使 TRL 下降也要谨慎解读")
        else:
            print("  （日志里还没有打扰感评分）")
    else:
        print("  （找不到 %s）" % args.log)

    print("\n" + HR)
    print("结论（脚本按预设标准给出，主观判断仍归你）：")
    print("  %s" % {
        "proceed": "推进 S2 实验室准备",
        "extend": "延长一轮交替（再 10 天）",
        "pivot": "暂停并转向（先查指标效标与卡片质量）",
    }.get(verdict, "数据不足，无法判定"))
    print(HR)
    return 0


def _pick_arm(arms, names):
    """按候选名匹配实验臂。"""
    for name in names:
        for arm in arms:
            if arm.lower() == name:
                return (arm, arms[arm])
    return None


if __name__ == "__main__":
    sys.exit(main())
