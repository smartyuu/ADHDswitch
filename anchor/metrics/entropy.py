"""上下文切换熵（Context-Switch Entropy, CSE）。

定义：在滑动窗口 W 内，对「前台应用身份」的分布计算香农熵，归一化到 [0,1]。

重要提醒（写在代码里以免误用）：
**熵本身不是好坏指标**，它只是状态变量。真正要预测的是「高熵 + 无产出」的组合。
参见 THEORY.md §C4 与 §T7。
"""

from __future__ import print_function

import math


# 敏感时段的占位名：只占位置，不携带任何内容。
REDACTED_SESSION = "redacted_session"


def shannon_entropy(counts):
    """由 {key: count} 计算香农熵（bit）。"""
    total = float(sum(counts.values()))
    if total <= 0:
        return 0.0
    entropy = 0.0
    for count in counts.values():
        if count <= 0:
            continue
        p = count / total
        entropy -= p * math.log(p, 2)
    return entropy


def normalized_entropy(counts, max_keys=None):
    """归一化熵。

    H(p) / log2(k)，其中 k = 出现的不同键数（若给定 max_keys 则用 max_keys）。
    这样「2 个应用各占一半」= 1.0，「4 个应用各占 1/4」= 1.0，
    而「4 个应用但只有一个占 90%」会显著低于 1.0 —— 这正是我们想要的
    「多线程混乱度」语义。
    """
    total = float(sum(counts.values()))
    if total <= 0:
        return 0.0
    keys = len([c for c in counts.values() if c > 0])
    if keys <= 1:
        return 0.0
    denominator = max_keys if max_keys else keys
    max_entropy = math.log(denominator, 2)
    if max_entropy <= 0:
        return 0.0
    return min(1.0, shannon_entropy(counts) / max_entropy)


def entropy_from_events(events, key="app", max_keys=None):
    """由事件列表算归一化熵（按事件数加权）。"""
    counts = {}
    for event in events:
        name = event.get(key) or "unknown"
        counts[name] = counts.get(name, 0) + 1
    return normalized_entropy(counts, max_keys=max_keys)


def entropy_by_duration(events, key="app", max_keys=None):
    """由事件列表按持续时长加权算熵（更接近真实注意力分布）。

    max_keys 传入时作为归一化基准（固定参考词表），
    这样不同时间窗口的 CSE 才可比 —— 这是跨日/跨臂比较的前提。

    敏感事件已在上游被替换成 `redacted_session` 占位（保留时间戳、无内容），
    它们会作为独立的“不可见会话”计入熵 —— 既不让上下文泄漏，
    也不让敏感时段从时间轴上凭空消失。
    """
    counts = {}
    redacted = 0
    for event in events:
        name = event.get(key) or "unknown"
        duration = float(event.get("duration") or 0.0)
        if duration <= 0:
            duration = 1.0
        if event.get("redacted") or name == REDACTED_SESSION:
            redacted += 1
            name = "%s:%d" % (REDACTED_SESSION, redacted)
        counts[name] = counts.get(name, 0.0) + duration
    return normalized_entropy(counts, max_keys=max_keys)


def reference_vocabulary(events, key="app"):
    """从一段数据里提取应用词表，作为跨窗口归一化的固定基准。"""
    vocab = set()
    for event in events:
        name = event.get(key)
        if name:
            vocab.add(name)
    return vocab


def entropy_against_vocab(events, vocab, key="app"):
    """以固定词表为基准计算归一化熵（跨窗口可比）。"""
    counts = {}
    for event in events:
        name = event.get(key) or "unknown"
        duration = float(event.get("duration") or 0.0)
        if duration <= 0:
            duration = 1.0
        counts[name] = counts.get(name, 0.0) + duration
    return normalized_entropy(counts, max_keys=max(len(vocab), 1))


def switch_count(events, window_sec=None):
    """统计窗口内的切换次数（相邻事件 app 不同即算一次切换）。"""
    if not events:
        return 0
    count = 0
    previous = None
    for event in events:
        app = event.get("app")
        if app and app != previous:
            if previous is not None:
                count += 1
            previous = app
    return count


def entropy_series(events, window_sec=3600, step_sec=300, key="app"):
    """生成时间序列上的熵曲线，用于可视化与状态判别。

    返回 [(ts, normalized_entropy, switch_count), ...]
    """
    if not events:
        return []
    ordered = sorted(events, key=lambda e: e["ts"])
    start = ordered[0]["ts"]
    end = ordered[-1]["ts"]
    series = []
    ts = start
    while ts <= end:
        window = [e for e in ordered if ts - window_sec <= e["ts"] < ts]
        if window:
            series.append((
                ts,
                entropy_by_duration(window, key=key),
                switch_count(window),
            ))
        ts += step_sec
    return series
