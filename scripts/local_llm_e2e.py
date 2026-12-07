"""真实本地端点（Ollama）端到端验证：上下文包 → LLM 压缩 → 断点卡。

验证 4 件事：
1. local 模式真的能调通（不是只有模板卡兜底）
2. 产出的卡是 llm 方法（不是降级）
3. 三段结构齐全（current_point / tried / next_step）
4. 保真度校验通过（内容有据可查，不是幻觉）
"""

from __future__ import print_function

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402

HR = "=" * 68

PACK = {
    "episode": {"workspace_key": "repo:adhdswitch", "started_at": 0,
                "ended_at": 100, "duration_sec": 100},
    "files": [
        {"path": r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
         "basename": "trl.py", "mtime": 100, "lines": 180},
        {"path": r"E:\yzh_project\adhdswitch\anchor\pipeline\flow.py",
         "basename": "flow.py", "mtime": 100, "lines": 320},
    ],
    "git": {"commits": [{"commit": "abc123", "subject": "fix TRL window"}],
            "uncommitted": {"count": 2}},
    "web": [{"title": "Task Resumption Lag research", "url": "https://example.com/trl"}],
    "voice_notes": [],
    "editor": {"path": r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
               "line": 42},
    "app_sequence": [{"app": "cursor"}, {"app": "cursor"}],
    "evidence_ids": [1, 2, 3],
}


def main():
    print(HR)
    print("真实本地端点 E2E（Ollama）")
    print(HR)

    cfg = {
        "seal": {"llm_mode": "local",
                 "llm_base_url": "http://localhost:11434",
                 "llm_model": "qwen2.5:7b",
                 "llm_api_key_env": "ANCHOR_LLM_API_KEY"},
        "privacy": {"allow_upload": True, "blacklist": [],
                    "redact_patterns": []},
    }
    os.environ.setdefault("ANCHOR_LLM_API_KEY", "local")

    compressor = CardCompressor(cfg, PrivacyFilter(cfg))

    t0 = time.time()
    card = compressor.compress(PACK)
    elapsed = time.time() - t0

    if not card:
        print("[FAIL] 没产出卡片")
        return 1

    method = card.get("method", "")
    degraded = bool(card.get("degraded"))
    body = card.get("body_md") or ""

    print("\n[1] 调用")
    print("  耗时       : %.1f 秒" % elapsed)
    print("  method     : %s" % method)
    print("  degraded   : %s" % degraded)
    print("  fidelity   : %.2f" % (card.get("fidelity") or 0))
    print("  latency_ms : %s" % card.get("latency_ms"))
    if card.get("issues"):
        print("  issues     : %s" % card["issues"])

    ok = True
    print("\n[2] 断言")
    if method.startswith("llm"):
        print("  [PASS] 走了 LLM 路径（不是模板兜底）")
    else:
        print("  [FAIL] 没有走 LLM 路径，降级成了 %s" % method)
        ok = False

    for key in ("卡点", "已尝试", "恢复第一步"):
        if key in body:
            print("  [PASS] 三段齐全：%s" % key)
        else:
            print("  [FAIL] 缺少段落：%s" % key)
            ok = False

    if (card.get("fidelity") or 0) >= 0.5:
        print("  [PASS] 保真度达标 (%.2f >= 0.50)" % (card.get("fidelity") or 0))
    else:
        print("  [FAIL] 保真度不足 (%.2f)" % (card.get("fidelity") or 0))
        ok = False

    print("\n[3] 卡片正文")
    for line in body.splitlines():
        if line.strip():
            print("  | %s" % line)

    print("\n" + HR)
    if ok:
        print("真实本地端点 E2E 全部通过 ✓")
        return 0
    print("有失败项 ✗")
    return 1


if __name__ == "__main__":
    sys.exit(main())
