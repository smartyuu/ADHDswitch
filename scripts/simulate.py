"""合成数据生成器 —— 用于验证管线与做冒烟测试。

生成一段模拟的「知识工作者一天」：
- 3–4 个代码任务来回切换
- 每次切出后有 2–20 分钟的重启延迟
- 夹杂浏览（技术文档 / 论坛）
- 夹杂 Git 提交与文件保存
- 可选：模拟高熵混乱时段（同时开多个应用）

用法：
    python scripts/simulate.py --hours 8 --out data/sim.db
    python -m anchor.cli report --day 2026-12-06

这是**开发工具**，不是数据采集的一部分。生成的库存在 data/sim_*.db，
与真实数据（data/anchor.db）物理隔离，避免污染个人轨迹。
"""

from __future__ import print_function

import argparse
import os
import random
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from anchor.pipeline.schema import (  # noqa: E402
    FILE_CHANGE, FOCUS_CHANGE, GIT_COMMIT, GIT_DIFF, WEB_VISIT, make_event,
)
from anchor.storage.db import Database  # noqa: E402

TASKS = [
    {"ws": "code:anchorswitch", "app": "code", "title": "anchor/metrics/trl.py",
     "files": ["E:/work/anchor/metrics/trl.py", "E:/work/anchor/metrics/entropy.py"],
     "repo": "E:/work/anchor"},
    {"ws": "code:paper", "app": "code", "title": "paper/proposal.md",
     "files": ["E:/work/paper/proposal.md", "E:/work/paper/theory.md"],
     "repo": "E:/work/paper"},
    {"ws": "code:webui", "app": "code", "title": "web/src/App.tsx",
     "files": ["E:/work/web/src/App.tsx"],
     "repo": "E:/work/web"},
    {"ws": "web:stackoverflow", "app": "chrome",
     "title": "Python sqlite WAL - Stack Overflow",
     "files": [], "repo": None},
    {"ws": "web:arxiv", "app": "chrome",
     "title": "arxiv 2301.00001",
     "files": [], "repo": None},
]

DISTRACTORS = ["bilibili", "wechat", "qq", "steam"]


def simulate(db, hours=8, seed=7, chaos_prob=0.25):
    random.seed(seed)
    now = time.time()
    start = now - hours * 3600
    ts = start
    events = []
    task_index = 0
    task = TASKS[0]

    while ts < now:
        # --- 在当前任务上工作一段时间 ---
        work_span = random.uniform(600, 2400)
        work_end = min(ts + work_span, now)
        while ts < work_end:
            # 文件保存
            if task["files"] and random.random() < 0.5:
                path = random.choice(task["files"])
                events.append(make_event(
                    FILE_CHANGE, ts, app="code", path=path, repo=task["repo"],
                    payload={"kind": "modified",
                             "change": "+ added line\n- removed line"},
                    workspace_key=task["ws"]))
            ts += random.uniform(30, 180)

        # Git 提交
        if task["repo"] and random.random() < 0.3:
            events.append(make_event(
                GIT_COMMIT, ts, app="git", repo=task["repo"],
                payload={"commit": "%012x" % random.getrandbits(48),
                         "subject": random.choice(
                             ["fix: correct TRL boundary", "feat: add scheduler",
                              "refactor: split metrics", "docs: update theory"]),
                         "files": [os.path.basename(f) for f in task["files"]]},
                workspace_key=task["ws"]))

        # --- 切换出去 ---
        next_task = random.choice(TASKS)
        if next_task["ws"] == task["ws"]:
            next_task = random.choice(TASKS)
        interrupt_start = ts
        # 中断时长：5–25 分钟
        interrupt = random.uniform(300, 1500)
        distractor = random.choice(DISTRACTORS) if random.random() < chaos_prob else None
        if distractor:
            events.append(make_event(
                FOCUS_CHANGE, ts, app=distractor, window_title="娱乐",
                workspace_key=distractor))
        # 浏览参考文档
        web = random.choice([t for t in TASKS if t["app"] == "chrome"])
        events.append(make_event(
            WEB_VISIT, ts, app="chrome", window_title=web["title"],
            url="https://%s/relevant/page" % web["ws"].split(":")[1],
            workspace_key=web["ws"]))

        # 中断期间可能有零散产出（别人的工作流）
        cursor = ts
        while cursor < interrupt_start + interrupt:
            cursor += random.uniform(60, 300)
            if cursor >= interrupt_start + interrupt:
                break
            events.append(make_event(
                FOCUS_CHANGE, cursor, app=random.choice(["chrome", "code"]),
                window_title="杂事", workspace_key="other"))
            if random.random() < 0.3:
                events.append(make_event(
                    FILE_CHANGE, cursor, app="code",
                    path="E:/work/other/scratch.py", repo=None,
                    payload={"kind": "modified"}, workspace_key="code:scratch"))

        # --- 回到任务：重启延迟 = interrupt ---
        ts = interrupt_start + interrupt
        events.append(make_event(
            FOCUS_CHANGE, ts, app=task["app"], window_title=task["title"],
            workspace_key=task["ws"]))
        # 回溯：先有 1–3 分钟的「只是看着」，然后才有产出
        ts += random.uniform(60, 180)
        if task["files"]:
            events.append(make_event(
                FILE_CHANGE, ts, app=task["app"], path=random.choice(task["files"]),
                repo=task["repo"], payload={"kind": "modified"},
                workspace_key=task["ws"]))
        task = next_task
        task_index += 1

    for event in events:
        db.insert_event(event)
    return len(events)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=float, default=8.0)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--out", default=None)
    parser.add_argument("--chaos", type=float, default=0.25)
    args = parser.parse_args()

    out = args.out or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "sim.db")
    if os.path.exists(out):
        os.remove(out)
    db = Database(out)
    count = simulate(db, hours=args.hours, seed=args.seed, chaos_prob=args.chaos)
    print("已生成 %d 条模拟事件 → %s" % (count, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
