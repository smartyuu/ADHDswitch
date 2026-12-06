"""LLM 连接诊断命令。

    python -m anchor.cli llm-check

检查当前端点配置、列出可用模型、发一次真实推理请求，
并给出可执行的修复建议。**绝不打印 token**。
"""

from __future__ import print_function

import sys

from .pipeline.llm_client import LLMClient, LLMError


def cmd_llm_check(args):
    from .config import get_config

    cfg = get_config()
    client = LLMClient(cfg, model=args.model)

    print("=" * 62)
    print("LLM 端点诊断")
    print("=" * 62)
    print("  base url   : %s" % (client.base_url or "(未配置)"))
    print("  model      : %s" % client.model)
    print("  认证方式   : %s" % ("已配置" if client.api_key else "缺失"))
    print("  seal 模式  : %s" % cfg.get_path("seal.llm_mode"))
    print("  judge 模式 : %s" % cfg.get_path("judge.llm_mode"))
    print("  允许出网   : %s" % cfg.get_path("privacy.allow_upload"))
    print()

    if not client.available:
        print("✗ 未配置端点或 key。")
        print()
        print("配置方式（任选其一）：")
        print("  1) 环境变量：")
        print("     $env:ANTHROPIC_BASE_URL='https://your-endpoint'")
        print("     $env:ANTHROPIC_AUTH_TOKEN='sk-...'")
        print("  2) config/config.yaml：")
        print("     seal:")
        print("       llm_base_url: https://your-endpoint")
        print("       llm_model: claude-sonnet-5-5")
        print("  3) 用户级 ~/.anchor/config.yaml")
        return 1

    models = client.list_models()
    print("[1] 模型列表")
    if models:
        for name in models:
            marker = " ← 当前" if name == client.model else ""
            print("    %s%s" % (name, marker))
    else:
        print("    ✗ 拿不到（端点不可达或 token 无效）")
    print()

    print("[2] 推理请求")
    try:
        text = client.complete("回复两个字：可用", max_tokens=16)
        print("    ✓ 成功：%s" % text[:60].replace("\n", " "))
        print("    端点形态：%s" % client.shape)
        print()
        print("结论：端点可用。可在 config.yaml 设 seal.llm_mode: cloud 启用。")
        return 0
    except LLMError as exc:
        print("    ✗ 失败：%s" % exc)
        print()
        print("排查建议：")
        if exc.category == "pool_exhausted":
            print("    · 该中转站的账号池当前无额度，属于供应商侧问题")
            print("    · 等待恢复，或换用其它端点/模型")
            print("    · 期间系统会自动降级到模板卡，功能不中断")
        elif exc.category == "upstream_unavailable":
            print("    · 上游账号被拒或不可用，同样是供应商侧问题")
            print("    · 换一个 base url 或联系供应商")
        elif exc.category == "model_unavailable":
            print("    · 用上面的模型列表里的完整 id 作为 llm_model")
        elif exc.category == "not_found":
            print("    · 路径不对：有些中转站需要 base url 已含 /v1")
            print("    · 试试把 llm_base_url 改成 .../v1")
        elif exc.category == "auth_failed":
            print("    · token 不对或已过期")
        else:
            print("    · 详见上方 category")
        return 1


def cmd_llm_selftest(args):
    """用真实端点跑一遍压缩 + 判别的离线自检。"""
    import os
    import tempfile

    from .config import get_config
    from .pipeline.compress import CardCompressor
    from .pipeline.judge import SemanticClassifier
    from .storage.privacy import PrivacyFilter

    cfg = get_config()
    cfg.set_path("privacy.allow_upload", True)

    pack = {
        "files": [{"path": "E:/work/anchor/metrics/trl.py", "basename": "trl.py",
                   "last_ts": 1000.0, "changes": 4, "repo": "E:/work/anchor"}],
        "git": {"repo": "E:/work/anchor", "commits": [
            {"commit": "abc123", "subject": "fix: TRL boundary"}], "uncommitted": None},
        "web": [{"url": "https://stackoverflow.com/q/1234", "title": "sqlite WAL"}],
        "voice_notes": [],
        "editor": {"path": "E:/work/anchor/metrics/trl.py", "line": 88, "col": 3},
        "app_sequence": [{"app": "code", "title": "trl.py", "ts": 900.0}],
        "evidence_ids": [1, 2, 3],
    }
    privacy = PrivacyFilter(cfg)

    print("[1] 压缩")
    compressor = CardCompressor(cfg, privacy)
    card = compressor.compress(pack)
    print("    method   : %s" % card.get("method"))
    print("    fidelity : %s" % card.get("fidelity"))
    print("    正文:")
    for line in (card.get("body_md") or "").splitlines():
        print("      %s" % line)
    if card.get("method") == "template":
        print("    （降级为模板卡）")

    print()
    print("[2] 语义判别")
    judge = SemanticClassifier(cfg, privacy=privacy)
    events = [{"ts": 100.0, "app": "chrome",
               "window_title": "Python sqlite WAL - Stack Overflow",
               "url": "https://stackoverflow.com/q/1234"}]
    verdict = judge.judge_activity(events)
    print("    verdict  : %s" % verdict.get("verdict"))
    print("    source   : %s" % verdict.get("source"))
    print("    reason   : %s" % verdict.get("reason"))

    return 0


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(prog="anchor-llm")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("check", help="端点诊断")
    p.add_argument("--model", default=None)
    p.set_defaults(func=cmd_llm_check)

    p = sub.add_parser("selftest", help="真实端点跑一遍压缩与判别")
    p.set_defaults(func=cmd_llm_selftest)

    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
