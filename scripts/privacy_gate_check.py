"""验证 local 模式在**未授权出网**（allow_upload=false）时仍能生成真卡片。

场景：用户用本地 Ollama，隐私设置为「内容绝不出网」。
`allow_upload=false` 是默认配置 —— 如果这里一刀切拦下，
本地模式也会被拦，卡片静默降级成模板卡，
A1/A2 臂拿到的就不是真卡片了。

判定标准：
- local + 回环地址 + allow_upload=false → 必须走 LLM 路径（method=llm:*）
- cloud + allow_upload=false             → 必须降级为模板卡
"""

from __future__ import print_function

import os
import sys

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
    ],
    "git": {"commits": [{"commit": "abc123", "subject": "fix TRL window"}],
            "uncommitted": {"count": 2}},
    "web": [],
    "voice_notes": [],
    "editor": {"path": r"E:\yzh_project\adhdswitch\anchor\metrics\trl.py",
               "line": 42},
    "app_sequence": [{"app": "cursor"}],
    "evidence_ids": [1, 2],
}


def build(mode, base_url, allow_upload):
    cfg = {
        "seal": {"llm_mode": mode,
                 "llm_base_url": base_url,
                 "llm_model": "qwen2.5:7b",
                 "llm_api_key_env": "ANCHOR_LLM_API_KEY"},
        "privacy": {"allow_upload": allow_upload, "blacklist": [],
                    "redact_patterns": []},
    }
    return CardCompressor(cfg, PrivacyFilter(cfg))


def main():
    print(HR)
    print("隐私闸门 vs 本地端点")
    print(HR)
    os.environ.setdefault("ANCHOR_LLM_API_KEY", "local")
    ok = True

    print("\n[1] local + 回环地址 + allow_upload=false")
    card = build("local", "http://localhost:11434", False).compress(PACK)
    method = card.get("method", "")
    print("  method   : %s" % method)
    print("  degraded : %s" % bool(card.get("degraded")))
    if method.startswith("llm"):
        print("  [PASS] 本地端点未被隐私闸门误拦，仍走 LLM 路径")
    else:
        print("  [FAIL] 本地端点被误拦，降级成了 %s" % method)
        ok = False

    print("\n[2] local + 非回环地址 + allow_upload=false")
    # 把 base url 指到非回环地址 → 视为出网 → 必须被拦
    card = build("local", "http://10.0.0.5:11434", False).compress(PACK)
    method = card.get("method", "")
    print("  method   : %s" % method)
    print("  degraded : %s" % bool(card.get("degraded")))
    if method == "template" and card.get("degraded"):
        print("  [PASS] 非回环地址被正确拦截，降级为模板卡")
    else:
        print("  [FAIL] 非回环地址未被拦截（method=%s）" % method)
        ok = False

    print("\n[3] cloud + allow_upload=false")
    card = build("cloud", "http://localhost:11434", False).compress(PACK)
    method = card.get("method", "")
    print("  method   : %s" % method)
    print("  degraded : %s" % bool(card.get("degraded")))
    if method == "template" and card.get("degraded"):
        print("  [PASS] cloud 模式未授权时被正确拦截")
    else:
        print("  [FAIL] cloud 模式未被拦截（method=%s）" % method)
        ok = False

    print("\n[4] cloud + allow_upload=true")
    card = build("cloud", "http://127.0.0.1:1", True).compress(PACK)
    method = card.get("method", "")
    print("  method   : %s" % method)
    print("  degraded : %s" % bool(card.get("degraded")))
    if method == "template" and card.get("degraded"):
        print("  [PASS] 授权后仍因端点不可达而降级（降级链完整）")
    else:
        print("  [FAIL] 降级链异常（method=%s）" % method)
        ok = False

    print("\n" + HR)
    print("隐私闸门验证全部通过 ✓" if ok else "有失败项 ✗")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
