"""任务重启延迟（Task Resumption Lag, TRL）派生 —— 本工作的主指标。

核心定义（见 PROPOSAL.md §1.3 C1）：

    TRL_prod = t(该工作区的首个产出事件) − t(离开该工作区)

「产出事件」是预先固定的、与任务无关的可观测代理（文件写入 / Git commit / 非只读 shell 命令），
因此用户不需要点任何按钮，TRL 完全由日志派生。

两个口径并列：
- TRL_prod   ：终点 = 首个产出事件（主指标）
- TRL_return ：终点 = 前台回到原应用且持续 > 30s（次指标，用于与既有文献对齐）

双口径的必要性：只切回窗口就能刷高 TRL_return，所以必须用 TRL_prod 作为硬终点。
"""

from __future__ import print_function

import json

from ..pipeline.schema import FOCUS_CHANGE, PRODUCING_KINDS, WEB_VISIT, is_producing


def _row_to_event(row):
    try:
        payload = json.loads(row["payload"] or "{}")
    except Exception:
        payload = {}
    return {
        "ts": row["ts"],
        "kind": row["kind"],
        "app": row["app"],
        "window_title": row["window_title"],
        "url": row["url"],
        "path": row["path"],
        "repo": row["repo"],
        "payload": payload,
        "workspace_key": row["workspace_key"],
        "sensitivity": row["sensitivity"],
    }


def load_events(db, start_ts, end_ts, kinds=None, workspace_key=None):
    rows = db.events_between(start_ts, end_ts, kinds=kinds, workspace_key=workspace_key)
    return [_row_to_event(r) for r in rows]


def first_productive_event(events, workspace_key=None, after_ts=None):
    """找到首个产出事件。

    判定「属于某工作区」：事件的 workspace_key 匹配，或（无 workspace_key 时）
    其 path 与该工作区的名称有交集。
    """
    needle = (workspace_key or "").split(":")[-1].lower()
    for event in events:
        if not is_producing(event):
            continue
        if after_ts is not None and event["ts"] < after_ts:
            continue
        if workspace_key is None:
            return event
        if event.get("workspace_key") == workspace_key:
            return event
        if event.get("workspace_key"):
            continue
        if event.get("path") and needle and needle in str(event["path"]).lower():
            return event
    return None


def trl_for_episode(db, episode, cfg=None):
    """计算单个 episode 的 TRL。"""
    from ..config import as_config

    cfg = as_config(cfg)
    cap = float(cfg.get_path("metrics.trl_cap_sec", 7200))
    dwell = float(cfg.get_path("metrics.return_min_dwell_sec", 30))
    window = float(cfg.get_path("metrics.entropy_window_sec", 3600))

    departed = episode["ended_at"]
    key = episode["workspace_key"]
    horizon = departed + max(window, cap)

    events = load_events(db, departed, horizon)
    events.sort(key=lambda e: e["ts"])

    # --- TRL_prod：终点是首个产出事件 ---
    productive = first_productive_event(events, workspace_key=key, after_ts=departed)
    trl_prod = None
    if productive is not None:
        trl_prod = productive["ts"] - departed

    # --- TRL_return：终点是前台回到 anchor_app 并持续足够久 ---
    anchor_app = episode["anchor_app"] or ""
    trl_return = None
    for index, event in enumerate(events):
        if event["kind"] not in (FOCUS_CHANGE, WEB_VISIT):
            continue
        if event.get("app") != anchor_app:
            continue
        if event["ts"] < departed:
            continue
        # 判定「持续停留」：在 dwell 秒内没有切到别的应用
        switched_away = False
        for later in events[index + 1:]:
            if later["ts"] > event["ts"] + dwell:
                break
            if later["kind"] in (FOCUS_CHANGE, WEB_VISIT) and later.get("app") != anchor_app:
                switched_away = True
                break
        if not switched_away:
            trl_return = event["ts"] - departed
            break

    never_returned = trl_prod is None
    if trl_prod is not None and trl_prod > cap:
        never_returned = True

    return {
        "episode_id": episode["id"],
        "workspace_key": key,
        "anchor_app": anchor_app,
        "departed_at": departed,
        "trl_prod": trl_prod,
        "trl_return": trl_return,
        "never_returned": never_returned,
        "capped": (trl_prod is not None and trl_prod > cap),
    }


def trl_series(db, start_ts, end_ts, cfg=None):
    """计算一个时间区间内所有 episode 的 TRL。"""
    episodes = db.episodes_ended_between(start_ts, end_ts)
    results = []
    for episode in episodes:
        if episode["ended_at"] is None:
            continue
        results.append(trl_for_episode(db, episode, cfg))
    return results


def summarize_trl(records):
    """汇总 TRL 统计（区分「长尾未返回」与「正常返回」）。"""
    normal = [r["trl_prod"] for r in records
              if r["trl_prod"] is not None and not r["capped"]]
    never = len([r for r in records if r["never_returned"]])
    total = len(records)
    stats = {
        "episodes": total,
        "returned": len(normal),
        "never_returned": never,
        "return_rate": (len(normal) / float(total)) if total else 0.0,
    }
    if normal:
        ordered = sorted(normal)
        stats.update({
            "trl_prod_mean": sum(normal) / float(len(normal)),
            "trl_prod_median": ordered[len(ordered) // 2],
            "trl_prod_p25": ordered[int(len(ordered) * 0.25)],
            "trl_prod_p75": ordered[min(len(ordered) - 1, int(len(ordered) * 0.75))],
            "trl_prod_min": ordered[0],
            "trl_prod_max": ordered[-1],
        })
    else:
        stats.update({
            "trl_prod_mean": None, "trl_prod_median": None,
            "trl_prod_p25": None, "trl_prod_p75": None,
            "trl_prod_min": None, "trl_prod_max": None,
        })
    returns = [r["trl_return"] for r in records if r["trl_return"] is not None]
    stats["trl_return_mean"] = (sum(returns) / float(len(returns))) if returns else None
    return stats


def find_goal_time(db, record, window=7200.0):
    """定位「首次对该工作区产生可见关注」的时刻（T_goal 的近似操作化）。"""
    departed = record["departed_at"]
    key = record["workspace_key"]
    needle = key.split(":")[-1].lower()
    events = load_events(db, departed, departed + window)
    for event in events:
        if event["kind"] in (FOCUS_CHANGE, WEB_VISIT):
            haystack = " ".join([
                str(event.get("app") or ""),
                str(event.get("window_title") or ""),
                str(event.get("url") or ""),
            ]).lower()
            if needle and needle in haystack:
                return event["ts"]
        elif event.get("path") and needle and needle in str(event["path"]).lower():
            return event["ts"]
    return None


def trl_decomposition(db, records, cfg=None):
    """TRL 分解：T_goal（再激活目标）与 T_state（重建任务状态）。

    依据 Altmann & Trafton (2002) 的激活模型，见 THEORY.md T3。
    """
    out = []
    for record in records:
        goal_ts = find_goal_time(db, record)
        trl = record.get("trl_prod")
        if goal_ts is None or trl is None:
            continue
        t_goal = goal_ts - record["departed_at"]
        t_state = trl - t_goal
        out.append({
            "episode_id": record["episode_id"],
            "t_goal": t_goal,
            "t_state": t_state,
            "trl_prod": trl,
            "state_ratio": (t_state / trl) if trl else None,
        })
    return out


def daily_trl_report(db, day_start, day_end, cfg=None):
    """生成某日的 TRL 汇总报告。"""
    records = trl_series(db, day_start, day_end, cfg)
    summary = summarize_trl(records)
    summary["records"] = records
    return summary


def productivity_stats(db, start_ts, end_ts):
    """产出事件密度（补充结果变量）。"""
    events = load_events(db, start_ts, end_ts, kinds=list(PRODUCING_KINDS))
    hours = max((end_ts - start_ts) / 3600.0, 1e-6)
    by_kind = {}
    for event in events:
        by_kind[event["kind"]] = by_kind.get(event["kind"], 0) + 1
    return {
        "producing_events": len(events),
        "events_per_hour": len(events) / hours,
        "by_kind": by_kind,
    }
