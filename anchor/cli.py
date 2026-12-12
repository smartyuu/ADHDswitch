"""命令行入口。

    python -m anchor.cli daemon
    python -m anchor.cli report [--day YYYY-MM-DD]
    python -m anchor.cli cards [--limit 20]
    python -m anchor.cli seal
    python -m anchor.cli accept <card_id>
    python -m anchor.cli status
    python -m anchor.cli regime <off|fixed|adaptive>
    python -m anchor.cli privacy wipe|audit|retention
"""

from __future__ import print_function

import argparse
import datetime
import os
import sys
import time

from .config import get_config, LOG_DIR
from .metrics.entropy import entropy_by_duration, switch_count
from .metrics.joint import anchor_trl_summary, fmt_duration, joint_context_metrics, trl_multi_summary
from .metrics.trl import daily_trl_report, load_events
from .pipeline.experiment import ExperimentMode
from .pipeline.ledger import LedgerBuilder, nudge_stats
from .pipeline.schema import FOCUS_CHANGE, WEB_VISIT
from .storage.db import get_db
from .storage.vault import CardVault


def _day_bounds(day=None):
    if day:
        base = datetime.datetime.strptime(day, "%Y-%m-%d")
    else:
        base = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = base.timestamp()
    return start, start + 86400, base.strftime("%Y-%m-%d")


def _fmt_sec(value):
    if value is None:
        return "-"
    value = int(value)
    if value < 60:
        return "%ds" % value
    return "%dm%02ds" % (value // 60, value % 60)


def cmd_daemon(args):
    from .daemon import AnchorDaemon, install_signal_handlers

    cfg = get_config()

    # --- 单实例守卫 ---
    # 开机自启 + 手动启动可能撞车。两个进程同时跑会重复计数切换与 episode，
    # 这对 TRL 实验是致命的（指标会被污染）。
    lock = None
    if not getattr(args, "no_lock", False):
        from .logging_setup import SingleInstanceLock

        lock = SingleInstanceLock(os.path.join(LOG_DIR, "anchor.lock"))
        if not lock.acquire():
            print("[anchor] 已有另一个守护进程在运行（锁：%s），本次退出。"
                  % lock.path)
            return 0

    # --- 日志轮转 ---
    logger = None
    if not getattr(args, "no_log", False):
        from .logging_setup import RotatingLogger

        logger = RotatingLogger(
            LOG_DIR, keep_days=int(cfg.get_path("collect.log_keep_days", 14)))
        path = logger.start()
        print("[anchor] 日志文件: %s" % path)

    daemon = AnchorDaemon(watch_paths=args.watch or None)
    install_signal_handlers(daemon)
    daemon.start()
    if args.regime:
        daemon.scheduler.set_regime(args.regime)
        # 持久化，重启后仍生效（N-of-1 实验臂切换需要跨会话一致）
        daemon.db.set_setting("regime", args.regime)
        print("[anchor] regime = %s" % args.regime)
    try:
        daemon.run()
    finally:
        if logger is not None:
            logger.stop()
        if lock is not None:
            lock.release()
    return 0


def cmd_report(args):
    cfg = get_config()
    db = get_db()
    start, end, day = _day_bounds(args.day)

    events = load_events(db, start, end)
    attention = [e for e in events if e["kind"] in (FOCUS_CHANGE, WEB_VISIT)]

    print("=" * 62)
    print("Anchor 报告 · %s" % day)
    print("=" * 62)

    summary = daily_trl_report(db, start, end, cfg)
    multi = trl_multi_summary(summary["records"])
    print("\n[任务重启延迟 TRL]")
    print("  episode 数        : %d" % summary["episodes"])
    print("  已返回            : %d  (返回率 %.0f%%)"
          % (summary["returned"], summary["return_rate"] * 100))
    print("  未在当日返回      : %d" % summary["never_returned"])
    if summary.get("trl_prod_mean") is not None:
        print("  TRL_prod 均值     : %s" % _fmt_sec(summary["trl_prod_mean"]))
        print("  TRL_prod 中位数   : %s" % _fmt_sec(summary["trl_prod_median"]))
        print("  TRL_prod 四分位   : %s ~ %s"
              % (_fmt_sec(summary["trl_prod_p25"]), _fmt_sec(summary["trl_prod_p75"])))
        trimmed = multi["return"]["trl_prod"].get("trimmed_mean")
        if trimmed is not None:
            print("  TRL_prod 截尾均值 : %s  ← 比均值更抗长尾"
                  % _fmt_sec(trimmed))
        print("  ※ 均值易被长中断拉偏，请以中位数为主")
    if summary.get("trl_return_mean") is not None:
        print("  TRL_return 均值   : %s" % _fmt_sec(summary["trl_return_mean"]))

    print("\n[多线程状态]")
    print("  切换次数          : %d" % switch_count(attention))
    print("  归一化切换熵 CSE  : %.3f" % entropy_by_duration(attention))
    workspaces = sorted(set(e.get("workspace_key") for e in events if e.get("workspace_key")))
    print("  涉及工作区        : %d" % len(workspaces))
    for key in workspaces[:8]:
        print("      - %s" % key)

    # --- CSE 必须与产出密度一起看 ---
    joint = joint_context_metrics(db, start, end, cfg)
    print("  产出密度          : %.2f 次/小时" % joint["output_density"])
    print("  CSE/产出密度      : %.4f" % joint["cse_per_output"])
    print("  状态判读          : %s"
          % {"stuck": "卡住乱切（高熵 + 低产出）",
             "parallel": "多线并行（高熵 + 高产出）",
             "focused": "专注（低熵）"}.get(joint["regime"], joint["regime"]))
    print("  ※ 高 CSE 单独看无意义，必须与产出密度一起解读")

    stats = nudge_stats(db, start, end)
    print("\n[提示剂量]")
    print("  展示 / 采纳 / 忽略: %d / %d / %d"
          % (stats["shown"], stats["accepted"], stats["dismissed"]))

    # --- 干预效应（锚点表）---
    effect = anchor_trl_summary(db, start, end)
    if effect["anchors"]:
        print("\n[干预效应]")
        print("  锚点 / 唤醒 / 产出: %d / %d / %d"
              % (effect["anchors"], effect["woken"], effect["completed"]))
        if effect["trl_exact"]["n"]:
            print("  精确 TRL（唤醒→产出）")
            print("      中位数         : %s"
                  % fmt_duration(effect["trl_exact"]["median"]))
            print("      均值           : %s"
                  % fmt_duration(effect["trl_exact"]["mean"]))
            print("      截尾均值       : %s"
                  % fmt_duration(effect["trl_exact"]["trimmed_mean"]))
        if effect["trl_total"]["n"]:
            print("  总中断（离开→产出）中位数: %s"
                  % fmt_duration(effect["trl_total"]["median"]))
        if effect["adopt_rate"] is not None:
            print("  采纳率            : %.0f%%" % (effect["adopt_rate"] * 100))

    # --- 实验臂 ---
    mode = ExperimentMode(cfg, db)
    print("\n[实验条件]")
    info = mode.describe()
    print("  实验臂            : %s" % info["mode"])
    print("  说明              : %s" % info["label"])

    ledger = LedgerBuilder(db, cfg)
    data = ledger.build(start, end)
    print("\n[产出账本]")
    print(ledger.render(data))

    if args.write:
        print("已写入: %s" % ledger.write(data))
    return 0


def cmd_cards(args):
    vault = CardVault()
    cards = vault.list_cards(args.limit)
    if not cards:
        print("还没有卡片。先运行 `python -m anchor.cli daemon` 采集一段时间。")
        return 0
    print("最近 %d 张断点卡:" % len(cards))
    for path in cards:
        print("  %s" % os.path.basename(path))
    return 0


def cmd_seal(args):
    from .daemon import AnchorDaemon

    daemon = AnchorDaemon()
    daemon.start()
    time.sleep(1.0)
    card_id = daemon.seal_now()
    daemon.stop()
    if card_id:
        print("已生成断点卡 #%s" % card_id)
    return 0 if card_id else 1


def cmd_accept(args):
    from .daemon import AnchorDaemon

    daemon = AnchorDaemon()
    script = daemon.accept_card(args.card_id)
    if script and args.run:
        os.system('cmd /c "%s"' % script)
    return 0 if script else 1


def cmd_restore(args):
    """重新执行某张卡片的恢复脚本（列表 / 重跑）。"""
    from .daemon import AnchorDaemon

    daemon = AnchorDaemon()
    if args.card_id is None:
        for row in daemon.db.query(
                "SELECT id, workspace_key, accepted_at FROM cards"
                " WHERE restore_manifest IS NOT NULL ORDER BY id DESC LIMIT 10"):
            print("  #%s %s accepted=%s" % (row["id"], row["workspace_key"],
                                           bool(row["accepted_at"])))
        return 0
    script = daemon.accept_card(args.card_id)
    if not script:
        print("无法恢复卡片 #%s" % args.card_id)
        return 1
    print("恢复脚本: %s" % script)
    return 0


def cmd_status(args):
    cfg = get_config()
    db = get_db()
    stats = db.stats()
    mode = ExperimentMode(cfg, db)
    print("Anchor 状态")
    print("-" * 40)
    print("  数据库      : %s" % db.path)
    print("  事件总数    : %d" % stats["events"])
    if stats["first_ts"]:
        print("  首次记录    : %s" % time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(stats["first_ts"])))
        print("  最近记录    : %s" % time.strftime(
            "%Y-%m-%d %H:%M", time.localtime(stats["last_ts"])))
    print("  LLM 模式    : %s" % cfg.get_path("seal.llm_mode"))
    print("  允许出网    : %s" % cfg.get_path("privacy.allow_upload"))
    print("  实验臂      : %s" % mode.current)
    print("  regime      : %s" % db.get_setting("regime", "adaptive"))
    print("  每日预算    : %s" % cfg.get_path("scheduler.daily_budget"))
    print("  episode 数  : %d" % db.query("SELECT COUNT(*) AS n FROM episodes")[0]["n"])
    print("  卡片数      : %d" % db.query("SELECT COUNT(*) AS n FROM cards")[0]["n"])
    print("  锚点数      : %d" % db.query("SELECT COUNT(*) AS n FROM anchors")[0]["n"])
    print("  LLM 调用数  : %d" % db.query("SELECT COUNT(*) AS n FROM llm_calls")[0]["n"])
    pending = db.query(
        "SELECT COUNT(*) AS n FROM anchors WHERE wake_at IS NULL AND card_id IS NOT NULL")
    print("  待唤醒锚点  : %d" % (pending[0]["n"] if pending else 0))
    return 0


def cmd_regime(args):
    """切换实验臂（legacy 别名）。

    **必须走 ExperimentMode** —— 只写 settings.regime 是不够的：
    主链路（flow）读的是 settings.mode，直接写 regime 会让
    「A0 基线」变成「A0 名字 + A2 行为」（照样弹卡片），
    整个 S1 对照实验就废了。
    """
    from .pipeline.experiment import ExperimentMode

    db = get_db()
    mode = ExperimentMode(get_config(), db)
    # regime 名 → mode 名
    name = args.mode
    mode_name = {
        "off": "baseline",
        "baseline": "baseline",
        "fixed": "static_card",
        "static_card": "static_card",
        "adaptive": "adaptive_card",
        "adaptive_card": "adaptive_card",
    }.get(name, name)
    mode.set(mode_name)
    info = ExperimentMode(get_config(), db).describe()
    print("regime 已设为 %s → 实验臂 %s" % (name, info["mode"]))
    print("  %s" % info["label"])
    print("  采集=%s 封存=%s 呈现=%s 择时=%s"
          % (info["collect"], info["seal"], info["show"], info["regime"]))
    print("  （下次启动守护进程时生效）")
    return 0


def cmd_privacy(args):
    db = get_db()
    if args.action == "wipe":
        if args.before:
            db.wipe(before_ts=time.time() - args.before * 86400)
            print("已删除 %d 天前的数据" % args.before)
        else:
            db.wipe()
            print("已清空全部数据")
    elif args.action == "retention":
        print("按留存策略处理了 %d 条记录" % db.vacuum_retention())
    elif args.action == "audit":
        from .storage.privacy import PrivacyFilter

        print("审计摘要: %s" % PrivacyFilter().audit_summary())
    return 0


def cmd_mode(args):
    """切换实验臂（对照实验三臂）。"""
    from .pipeline.experiment import ALL_MODES, ExperimentMode

    db = get_db()
    mode = ExperimentMode(get_config(), db)
    if args.mode == "show":
        info = mode.describe()
        print("当前实验臂: %s" % info["mode"])
        print("  说明      : %s" % info["label"])
        print("  采集      : %s" % ("开" if info["collect"] else "关"))
        print("  卡片封存  : %s" % ("开" if info["seal"] else "关"))
        print("  呈现卡片  : %s" % ("开" if info["show"] else "关"))
        print("  择时策略  : %s" % info["regime"])
        return 0

    mode.set(args.mode)
    print("实验臂已设为 %s（立即生效，跨会话持久）" % args.mode)
    print("  %s" % ExperimentMode(get_config(), db).label)
    return 0


def cmd_show_card(args):
    """在浮窗里查看一张断点卡（查看 / 一键打开 / 忽略）。"""
    from .daemon import AnchorDaemon

    daemon = AnchorDaemon()
    item = daemon._show_card_panel(args.card_id)
    if item is None:
        print("无法显示卡片 #%s" % args.card_id)
        return 1
    print("已在浮窗中显示卡片 #%s" % args.card_id)
    print("（若无 GUI 环境，提示会写入 vault/inbox/）")
    return 0


def cmd_dismiss(args):
    """忽略一张卡片。"""
    from .daemon import AnchorDaemon

    daemon = AnchorDaemon()
    ok = daemon.dismiss_card(args.card_id)
    if ok:
        print("已忽略卡片 #%s" % args.card_id)
    return 0 if ok else 1


def cmd_llm_check(args):
    """LLM 端点诊断（转发到 anchor.llm_check）。"""
    from .llm_check import cmd_llm_check as _check

    class _Args(object):
        model = args.model

    return _check(_Args())


def cmd_export(args):
    """导出研究数据（CSV / JSONL / MD）。

    包含：锚点（含 TRL 细粒度）、LLM 调用元信息（误差分析）、
    卡片、episode，以及带口径说明的指标摘要。
    """
    sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))
    try:
        from scripts.export_data import export_all, summary_text
    except ImportError:
        print("找不到 scripts/export_data.py，无法导出。")
        return 1

    db = get_db()
    if args.day:
        base = datetime.datetime.strptime(args.day, "%Y-%m-%d")
        start = base.timestamp()
        end = start + 86400
    else:
        start, end = 0.0, time.time() + 1

    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)

    stats = export_all(db, start, end, out_dir)
    print("已导出到 %s" % out_dir)
    for name, count in sorted(stats.items()):
        print("  %-24s %d 行" % (name, count))
    print()
    print(summary_text(db, start, end))
    return 0


def cmd_projects(args):
    """登记/查看「主工作区」项目目录。

    登记后，这些目录的任务身份绝对稳定（repo:<name>），
    不再依赖窗口标题 —— 这就是「主工作区」的定义方式。
    """
    cfg = get_config()
    raw = list(cfg.get_path("scope.projects", []) or [])

    if args.remove and args.path:
        target = os.path.abspath(os.path.expanduser(args.path)).lower()
        kept = []
        for item in raw:
            path = item.get("path") if isinstance(item, dict) else item
            if path and os.path.abspath(os.path.expanduser(path)).lower() == target:
                continue
            kept.append(item)
        _save_projects(cfg, kept)
        print("已移除: %s" % args.path)
        return 0

    if args.path:
        abs_path = os.path.abspath(os.path.expanduser(args.path))
        if not os.path.isdir(abs_path):
            print("目录不存在: %s" % abs_path)
            return 1
        name = args.name or os.path.basename(abs_path.rstrip(os.sep)).lower()
        entry = {"path": abs_path, "name": name}
        # 去重
        kept = []
        for item in raw:
            path = item.get("path") if isinstance(item, dict) else item
            if path and os.path.abspath(os.path.expanduser(path)).lower() \
                    == abs_path.lower():
                continue
            kept.append(item)
        kept.append(entry)
        _save_projects(cfg, kept)
        print("已登记项目: %s  (name=%s, scope=repo:%s)"
              % (abs_path, name, name))
        print("提示：重启守护进程后生效。")
        return 0

    # 只查看
    print("已登记的「主工作区」项目：")
    if not raw:
        print("  （无）用 `anchor projects <目录> [--name 名称]` 登记")
        return 0
    for item in raw:
        if isinstance(item, dict):
            path = item.get("path", "")
            name = item.get("name", "")
        else:
            path = item
            name = os.path.basename(str(path).rstrip("\\/")).lower()
        exists = "✓" if os.path.isdir(path) else "✗ 目录不存在"
        print("  %-8s %s  (name=%s)" % (exists, path, name))
    return 0


def _save_projects(cfg, entries):
    """把项目登记写回配置文件。"""
    import yaml

    from .config import PROJECT_CONFIG_PATH

    path = PROJECT_CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except Exception:
        data = {}
    scope = data.setdefault("scope", {})
    scope["projects"] = entries
    with open(path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(data, handle, allow_unicode=True, sort_keys=False)
    print("已写入 %s" % path)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="anchor", description="Anchor · 面向 ADHD 的自适应断点锚定系统")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("daemon", help="运行采集守护进程")
    p.add_argument("--watch", nargs="*", help="额外监听的目录")
    p.add_argument("--regime", choices=["off", "fixed", "adaptive"])
    p.add_argument("--no-lock", action="store_true",
                   help="跳过单实例锁（调试用；并发会污染指标）")
    p.add_argument("--no-log", action="store_true",
                   help="不重定向到日志文件（前台调试用）")
    p.set_defaults(func=cmd_daemon)

    p = sub.add_parser("report", help="生成指标报告")
    p.add_argument("--day", help="YYYY-MM-DD，默认今天")
    p.add_argument("--write", action="store_true", help="同时写入 vault/daily")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("cards", help="列出卡片")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_cards)

    p = sub.add_parser("seal", help="手动封存当前工作区")
    p.set_defaults(func=cmd_seal)

    p = sub.add_parser("accept", help="采纳卡片并生成重建脚本")
    p.add_argument("card_id", type=int)
    p.add_argument("--run", action="store_true", help="立即执行脚本")
    p.set_defaults(func=cmd_accept)

    p = sub.add_parser("status", help="查看系统状态")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("regime", help="切换实验臂")
    p.add_argument("mode", choices=["off", "fixed", "adaptive"])
    p.set_defaults(func=cmd_regime)

    p = sub.add_parser("privacy", help="隐私操作")
    p.add_argument("action", choices=["wipe", "audit", "retention"])
    p.add_argument("--before", type=int, help="保留最近 N 天")
    p.set_defaults(func=cmd_privacy)

    p = sub.add_parser("llm-check", help="LLM 端点诊断")
    p.add_argument("--model", default=None)
    p.set_defaults(func=cmd_llm_check)

    p = sub.add_parser("mode", help="实验条件开关（对照实验三臂）")
    p.add_argument("mode", nargs="?", default="show",
                   choices=["baseline", "static_card", "adaptive_card", "show"],
                   help="baseline=只测不打扰 / static_card=固定时机 / "
                        "adaptive_card=自适应；show=查看当前")
    p.set_defaults(func=cmd_mode)

    p = sub.add_parser("show-card", help="浮窗查看断点卡")
    p.add_argument("card_id", type=int)
    p.set_defaults(func=cmd_show_card)

    p = sub.add_parser("dismiss", help="忽略一张卡片")
    p.add_argument("card_id", type=int)
    p.set_defaults(func=cmd_dismiss)

    p = sub.add_parser("restore", help="查看/重跑卡片恢复脚本")
    p.add_argument("card_id", type=int, nargs="?", default=None)
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("export", help="导出研究数据（CSV/JSONL/MD）")
    p.add_argument("--out", default="data/export", help="导出目录")
    p.add_argument("--day", default=None, help="YYYY-MM-DD，默认全部")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("projects", help="登记/查看「主工作区」项目目录")
    p.add_argument("path", nargs="?", default=None, help="项目目录路径")
    p.add_argument("--name", default=None, help="项目名（默认取目录名）")
    p.add_argument("--remove", action="store_true", help="移除登记")
    p.set_defaults(func=cmd_projects)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
