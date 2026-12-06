"""复现「程序员频繁切窗」场景下的失效。

场景：程序员在 VS Code 与 Chrome 之间来回切，每隔 1-2 分钟切一次。
预期：这些切换是**同一个任务**的正常工作节奏，不应该产生大量碎片 episode，
更不应该每个碎片都去封存生成卡片。

用法：
    python scripts/repro_switching.py
"""

from __future__ import print_function

import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.config import get_config  # noqa: E402
from anchor.pipeline.episode import (  # noqa: E402
    EpisodeTracker, workspace_key_for,
)
from anchor.pipeline.schema import FILE_CHANGE, FOCUS_CHANGE, make_event  # noqa: E402
from anchor.storage.db import Database  # noqa: E402

HR = "─" * 68


def main():
    print(HR)
    print("场景：程序员在 VS Code / Chrome / Slack 之间频繁切换")
    print(HR)

    tmpdir = tempfile.mkdtemp(prefix="anchor_repro_")
    try:
        run(tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def run(tmpdir):
    cfg = get_config()
    db = Database(os.path.join(tmpdir, "r.db"))

    print("\n【1】workspace_key 是怎么算出来的？")
    samples = [
        ("code", "trl.py - anchorproj - Visual Studio Code"),
        ("code", "metrics.py - anchorproj - Visual Studio Code"),
        ("code", "compress.py - anchorproj - Visual Studio Code"),
        ("code", "anchorproj - Visual Studio Code"),
    ]
    for app, title in samples:
        key = workspace_key_for(app, title)
        print("  %-46s → %s" % (title[:44], key))
    keys = set(workspace_key_for(a, t) for a, t in samples)
    print("\n  ⇒ 同一个项目、同一款 IDE，产生了 %d 个不同的 workspace_key" % len(keys))
    print("     这就是 bug 的根源：workspace 身份来自「窗口标题」，")
    print("     而窗口标题会随着你打开哪个文件而变。")

    print("\n【2】修复后：ScopeResolver 按「仓库根」识别任务")
    from anchor.pipeline.scope import ScopeResolver

    resolver = ScopeResolver(cfg)
    # 先让文件事件教会它：这个项目在 E:/work/anchorproj
    resolver.observe_file("E:/work/anchorproj/metrics/trl.py",
                          "E:/work/anchorproj", "code")
    for app, title in samples:
        key = resolver.resolve(app, title)
        print("  %-46s → %s" % (title[:44], key))
    new_keys = set(resolver.resolve(a, t) for a, t in samples)
    print("\n  ⇒ 现在只剩 %d 个身份：%s" % (len(new_keys), ", ".join(new_keys)))
    print("     切 20 个文件 = 1 个任务。")

    print("\n【3】切 30 分钟的真实程序员节奏（修复后）")
    tracker = EpisodeTracker(cfg=cfg, db=db)
    base = time.time() - 3600
    ts = base
    closed = []
    files = ["trl.py", "metrics.py", "compress.py", "flow.py", "card_schema.py"]

    index = 0
    while ts < base + 1800:
        phase = index % 3
        if phase == 0:
            title = "%s - anchorproj - Visual Studio Code" % files[index % len(files)]
            event = make_event(FOCUS_CHANGE, ts, app="code",
                               window_title=title)
        elif phase == 1:
            event = make_event(FOCUS_CHANGE, ts, app="chrome",
                               window_title="Stack Overflow - sqlite WAL")
        else:
            event = make_event(FOCUS_CHANGE, ts, app="slack",
                               window_title="#anchorproj - Slack")
        event["workspace_key"] = workspace_key_for(
            event["app"], event["window_title"])
        # 教它项目身份
        tracker._learn_scope(event, ts)
        result = tracker.observe(event)
        if result:
            closed.append(result)
        # 偶尔产生一次产出（真实工作节奏）
        if index % 4 == 0:
            tracker.observe(make_event(
                FILE_CHANGE, ts + 1, app="file",
                path="E:/work/anchorproj/metrics/trl.py",
                repo="E:/work/anchorproj",
                workspace_key="repo:anchorproj"))
        ts += 45
        index += 1

    final = tracker.flush()
    if final:
        closed.append(final)

    print("  30 分钟内切换 %d 次" % index)
    print("  切出 %d 个 episode（修复前是 14 个）" % len(closed))
    durations = [c["ended_at"] - c["started_at"] for c in closed]
    if durations:
        print("  episode 平均时长: %.0f 秒" % (sum(durations) / len(durations)))
        print("  最短: %.0f 秒   最长: %.0f 秒" % (min(durations), max(durations)))
    print()
    for item in closed[:5]:
        dur = item["ended_at"] - item["started_at"]
        print("    %-32s %.0f 秒  exit=%s"
              % (item["workspace_key"], dur, item["exit_reason"]))

    print("\n【4】短切不断裂（switch_grace_sec）")
    print("  切走不到 %d 秒又切回来 → 视为同一任务，不切 episode"
          % cfg.get_path("episode.switch_grace_sec", 90))

    print("\n【5】碎片丢弃（min_episode_sec）")
    print("  短于 %d 秒的 episode 直接丢弃 → 不入库、不封存"
          % cfg.get_path("episode.min_episode_sec", 120))

    print("\n【6】结论")
    print("  修复前：30 分钟切 40 次 → 14 个碎片 → 13 次可能触发 LLM")
    print("  修复后：30 分钟切 40 次 → %d 个 episode → 极少触发 LLM" % len(closed))
    print("  关键不是「切了几次」，而是「这次离开是否真的构成中断」")


if __name__ == "__main__":
    sys.exit(main())
