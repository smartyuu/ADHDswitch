"""S1 冒烟测试（单实例守护进程）。

验证真实环境下的：
- 工作区识别（登记项目是否生效、Cursor 多项目是否隔离）
- 采集是否正常（事件无重复）
- 导出是否完整

**注意**：本脚本是「前台跑 N 秒」的冒烟，不是完整工作日。
真正的 24 小时冒烟请在交互式终端跑：
    python -m anchor.cli daemon --watch E:\\yzh_project\\adhdswitch

本脚本会先检查是否已有 daemon 在跑 —— 两个 daemon 会导致事件翻倍。
"""

from __future__ import print_function

import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.storage.db import get_db  # noqa: E402

HR = "=" * 72


def running_daemons():
    """检测已有 daemon 进程（Windows）。"""
    if os.name != "nt":
        return []
    try:
        out = subprocess.check_output(
            ["wmic", "process", "where",
             "name='python.exe'", "get", "CommandLine"],
            stderr=subprocess.DEVNULL)
        text = out.decode("utf-8", "replace")
        return [line for line in text.splitlines()
                if "anchor.cli" in line and "daemon" in line]
    except Exception:
        return []


def main():
    seconds = int(os.environ.get("SMOKE_SECONDS", "12"))

    print(HR)
    print("S1 冒烟测试")
    print(HR)

    existing = running_daemons()
    if existing:
        print("[!] 检测到 %d 个已在运行的 daemon：" % len(existing))
        for line in existing:
            print("    %s" % line.strip())
        print("    两个 daemon 会让每个事件记两遍 —— 先停掉再跑。")
        return 1
    print("[ok] 没有其它 daemon 在运行")

    db = get_db()
    before = db.query("SELECT COUNT(*) AS n FROM events")[0]["n"]
    before_id = db.query("SELECT MAX(id) m FROM events")[0]["m"] or 0
    print("[ok] 起始事件数: %d" % before)

    print("\n启动守护进程（%d 秒）...\n" % seconds)
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "anchor.cli", "daemon",
         "--watch", r"E:\yzh_project\adhdswitch"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1)

    lines = []
    deadline = time.time() + seconds
    import threading

    def _reader():
        try:
            for line in proc.stdout:
                lines.append(line.rstrip())
                print("  >> " + line.rstrip())
        except Exception:
            pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.3)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    thread.join(timeout=2)

    after = db.query("SELECT COUNT(*) AS n FROM events")[0]["n"]
    added = after - before
    distinct = db.query(
        "SELECT COUNT(*) AS n FROM (SELECT DISTINCT ts,kind,app,window_title,"
        "path,url FROM events WHERE ts > ?)",
        (before and db.query("SELECT MAX(ts) n FROM events")[0]["n"] or 0,)
    )[0]["n"]

    print("\n" + HR)
    print("[1] 采集")
    print("  新增事件: %d" % added)
    # 只统计**本次运行新增**的事件。
    # 早先版本扫全表，历史遗留的重复行会让每次冒烟都误报，
    # 在 18 天试验里会让人以为采集又坏了。
    dupes = db.query(
        "SELECT COUNT(*) AS n FROM (SELECT ts,kind,app,window_title,path,url,"
        "COUNT(*) c FROM events WHERE id > ? GROUP BY ts,kind,app,window_title,"
        "path,url HAVING c > 1)", (before_id,))[0]["n"]
    print("  重复事件组: %d %s" % (dupes, "(ok)" if dupes == 0 else "(有问题!)"))

    print("\n[2] 工作区识别")
    rows = db.query(
        "SELECT workspace_key, COUNT(*) n FROM events WHERE ts > ?"
        " GROUP BY workspace_key ORDER BY n DESC LIMIT 10",
        (time.time() - 300,))
    for row in rows:
        print("  %-26s %d 条" % (row["workspace_key"], row["n"]))

    print("\n[3] 降级路径检查")
    cards = db.query("SELECT COUNT(*) n FROM cards")[0]["n"]
    calls = db.query("SELECT COUNT(*) n FROM llm_calls")[0]["n"]
    degraded = db.query(
        "SELECT COUNT(*) n FROM cards WHERE degraded=1")[0]["n"]
    print("  卡片 %d 张（其中降级 %d）｜ llm_calls %d 条" % (cards, degraded, calls))
    print("  (A0 基线臂不封存，所以卡片数应为 0)")

    print(HR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
