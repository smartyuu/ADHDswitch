"""TRL 细粒度口径 + CSE 联合指标。

用户需求 §3：
- TRL 补充细粒度指标：除「是否返回」和「返回率」，加上**已返回 episode 的
  TRL 中位数/均值（秒）**，因为均值极易被长中断拉偏。
- CSE 结合「有效产出」解读：高 CSE 既可能代表多线跳转，也可能代表卡住乱切。
  把 **CSE + 单位时间产出事件数** 结合起来看，比单独看 CSE 更有解释力。

**为什么要拆这么多口径**

一个笼统的「TRL 均值」在真实数据上几乎没有解释力，因为：
- 分布重尾（有人 5 分钟回来，有人 4 小时才回来）
- 长中断会把均值拉高，掩盖中位数的变化
- 「未返回」的比例受 cap 设定影响，不同 cap 下不可比

所以这里给出**一组口径**，而不是一个数：

    trl_prod          硬终点：首个产出事件（主指标）
    trl_return        软终点：前台回到原应用并停留 ≥ 30s
    trl_exact         干预效应：唤醒（切回）→ 首个产出
    trl_total         总中断时长：离开 → 首个产出

`trl_exact` 是最重要的新增 —— 它只测「干预之后的那一段」，
不受「离开时长」的长尾干扰，是做 A0/A1/A2 对照时最干净的因变量。

**CSE 的联合解读**

定义两个复合量：

    output_density  = 单位时间产出事件数          （高 = 在干活）
    cse_per_output  = CSE / (1 + output_density)  （高 = 乱切且没产出）

`cse_per_output` 才是「卡住乱切」的信号 —— 高熵 + 低产出。
单独的 CSE 高，只说明切换多，可能是健康的并行工作。
"""

from __future__ import print_function

import json
import math
import statistics

from ..pipeline.schema import (
    FOCUS_CHANGE, PRODUCING_KINDS, WEB_VISIT, is_producing,
)


# --------------------------------------------------------------------------
# 描述统计
# --------------------------------------------------------------------------
def describe(values):
    """一组数值的稳健描述统计（不返回均值以外的极端敏感量）。

    刻意同时给出 median 与 mean，并附 trimmed mean：
    均值会被长尾拉偏，中位数稳，trimmed mean 是两者的折中。
    """
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return {"n": 0, "mean": None, "median": None, "p25": None,
                "p75": None, "min": None, "max": None, "trimmed_mean": None,
                "stdev": None}
    ordered = sorted(clean)
    n = len(ordered)
    result = {
        "n": n,
        "mean": statistics.mean(ordered),
        "median": statistics.median(ordered),
        "p25": _percentile(ordered, 0.25),
        "p75": _percentile(ordered, 0.75),
        "min": ordered[0],
        "max": ordered[-1],
        "stdev": statistics.stdev(ordered) if n > 1 else 0.0,
    }
    # trimmed mean：去掉上下各 10%，对长尾稳健
    trim = int(n * 0.1)
    core = ordered[trim:n - trim] if n - 2 * trim >= 1 else ordered
    result["trimmed_mean"] = statistics.mean(core)
    return result


def _percentile(ordered, q):
    if not ordered:
        return None
    index = int(len(ordered) * q)
    return ordered[min(len(ordered) - 1, index)]


def fmt_duration(seconds):
    """秒 → 人类可读。"""
    if seconds is None:
        return "-"
    seconds = int(round(float(seconds)))
    if seconds < 60:
        return "%ds" % seconds
    if seconds < 3600:
        return "%dm%02ds" % (seconds // 60, seconds % 60)
    return "%dh%02dm" % (seconds // 3600, (seconds % 3600) // 60)


# --------------------------------------------------------------------------
# TRL 多口径汇总
# --------------------------------------------------------------------------
def trl_multi_summary(records):
    """多口径 TRL 汇总。

    records 来自 trl_series()，额外支持 anchors 表的 trl_exact / trl_total。

    返回结构：
    {
      "episodes": N,
      "return": {
         "rate": 0.62,
         "trl_prod":   {…describe…},
         "trl_return": {…describe…},
      },
      "never_returned": N,
      "capped": N,
      "note": "..."
    }
    """
    total = len(records)
    normal = [r["trl_prod"] for r in records
              if r.get("trl_prod") is not None and not r.get("capped")]
    returns = [r["trl_return"] for r in records if r.get("trl_return") is not None]

    return {
        "episodes": total,
        "return": {
            "count": len(normal),
            "rate": (len(normal) / float(total)) if total else 0.0,
            "trl_prod": describe(normal),
            "trl_return": describe(returns),
        },
        "never_returned": sum(1 for r in records if r.get("never_returned")),
        "capped": sum(1 for r in records if r.get("capped")),
        "note": ("均值易被长中断拉偏，请以 median 与 trimmed_mean 为主；"
                 "return.rate 与 trl_prod.median 需成对解读"),
    }


def anchor_trl_summary(db, start_ts, end_ts):
    """锚点表的 TRL 汇总（干预效应的直接证据）。

    trl_exact  = 唤醒 → 首次产出   ← 干预后的那一段（主）
    trl_total  = 离开 → 首次产出   ← 总中断时长（与文献对齐）
    """
    rows = db.anchors_between(start_ts, end_ts)
    exact = [r["trl_exact"] for r in rows if r["trl_exact"] is not None]
    total = [r["trl_total"] for r in rows if r["trl_total"] is not None]

    woken = [r for r in rows if r["wake_at"] is not None]
    completed = [r for r in rows if r["first_output_at"] is not None]
    adopted = [r for r in rows if r["adopted"]]
    dismissed = [r for r in rows if r["dismissed"]]

    return {
        "anchors": len(rows),
        "woken": len(woken),
        "completed": len(completed),
        "adopted": len(adopted),
        "dismissed": len(dismissed),
        "adopt_rate": (len(adopted) / float(len(woken))) if woken else None,
        "trl_exact": describe(exact),
        "trl_total": describe(total),
        "note": ("trl_exact 是干预效应的主指标（唤醒→产出）；"
                 "trl_total 是总中断时长（离开→产出）"),
    }


# --------------------------------------------------------------------------
# CSE 联合指标
# --------------------------------------------------------------------------
def joint_context_metrics(db, start_ts, end_ts, cfg=None):
    """CSE + 有效产出密度的联合指标。

    返回：
    {
      "cse": 0.814,
      "output_density": 12.3,       # 每小时产出事件数
      "cse_per_output": 0.061,       # 归一化熵 / (1 + 密度)
      "regime": "stuck" | "parallel" | "focused",
      "switches": N,
      "note": "..."
    }

    regime 的判读：
      focused   高产出 + 低熵   —— 专注
      parallel  高产出 + 高熵   —— 多线并行（可能是健康的）
      stuck     低产出 + 高熵   —— 卡住乱切（这才是要干预的）
    """
    from ..config import as_config
    from ..metrics.entropy import entropy_by_duration, switch_count

    cfg = as_config(cfg)
    events = _load(db, start_ts, end_ts)
    attention = [e for e in events if e["kind"] in (FOCUS_CHANGE, WEB_VISIT)]
    producing = [e for e in events if e["kind"] in PRODUCING_KINDS]

    hours = max((end_ts - start_ts) / 3600.0, 1e-6)
    cse = entropy_by_duration(attention) if attention else 0.0
    density = len(producing) / hours

    # 归一化熵除以产出密度：高熵 + 低产出 → 高值 → 「卡住乱切」
    cse_per_output = cse / (1.0 + density)

    # 判读阈值（相对值，避免绝对阈值在不同人身上失效）
    median_density = float(cfg.get_path("metrics.density_reference", 8.0))
    high_cse = cse >= float(cfg.get_path("metrics.high_cse_threshold", 0.6))
    high_density = density >= median_density

    if high_cse and not high_density:
        regime = "stuck"
    elif high_cse and high_density:
        regime = "parallel"
    else:
        regime = "focused"

    return {
        "cse": cse,
        "output_density": density,
        "cse_per_output": cse_per_output,
        "regime": regime,
        "switches": switch_count(attention),
        "producing_events": len(producing),
        "hours": hours,
        "note": ("高 CSE 单独看无意义（可能是健康的并行工作）；"
                 "cse_per_output 与 regime 才是「卡住乱切」的信号"),
    }


def regime_by_day(db, start_ts, end_ts, cfg=None):
    """逐日计算联合指标（做时间序列用）。"""
    out = []
    day = _day_start(start_ts)
    while day < end_ts:
        end = min(day + 86400, end_ts)
        metrics = joint_context_metrics(db, day, end, cfg)
        metrics["day"] = _day_str(day)
        out.append(metrics)
        day += 86400
    return out


def joint_index_table(db, start_ts, end_ts, cfg=None):
    """把联合指标整理成表格行（便于 CSV 导出）。"""
    rows = []
    for item in regime_by_day(db, start_ts, end_ts, cfg):
        rows.append({
            "day": item["day"],
            "cse": item["cse"],
            "output_density": item["output_density"],
            "cse_per_output": item["cse_per_output"],
            "regime": item["regime"],
            "switches": item["switches"],
            "producing_events": item["producing_events"],
        })
    return rows


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------
def _load(db, start_ts, end_ts):
    from ..metrics.trl import load_events

    return load_events(db, start_ts, end_ts)


def _day_start(ts):
    import time

    return time.mktime(time.localtime(ts)[:3] + (0, 0, 0, 0, 0, -1))


def _day_str(ts):
    import time

    return time.strftime("%Y-%m-%d", time.localtime(ts))
