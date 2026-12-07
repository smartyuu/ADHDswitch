"""LLM 压缩路径的离线验证（用假服务端，不出网）。

验证三件事：
1. 三段式输出能被正确解析
2. 溯源校验能识别「幻觉」（引用不存在的文件）
3. 校验不通过时会降级到模板卡，而不是发出无根据的断言

用法：
    python scripts/llm_stub_check.py
"""

from __future__ import print_function

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from anchor.pipeline.compress import CardCompressor  # noqa: E402
from anchor.storage.privacy import PrivacyFilter  # noqa: E402

PACK = {
    "episode": {"workspace_key": "code:anchor", "anchor_app": "code"},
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

RESPONSES = {
    "grounded": (
        "卡点：修复 metrics/trl.py 第 88 行的 TRL 边界判断\n"
        "已尝试：查询 sqlite WAL 行为；提交 abc123 修复 TRL boundary\n"
        "恢复第一步：打开 E:/work/anchor/metrics/trl.py 第 88 行"
    ),
    "hallucinated": (
        "卡点：重写 quantum_kernel.rs 中的调度器\n"
        "已尝试：调试 kubernetes 部署脚本\n"
        "恢复第一步：打开 E:/work/anchor/distributed/quantum_kernel.rs"
    ),
    "garbage": "今天工作很努力，继续保持！",
}

MODE = {"response": "grounded"}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            payload = {}
        content = RESPONSES.get(MODE["response"], RESPONSES["grounded"])
        response = {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
        }
        data = json.dumps(response).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever)
    thread.daemon = True
    thread.start()
    print("[stub] 假 LLM 端点已启动: http://127.0.0.1:%d/v1" % port)

    failures = []

    def check(label, condition, detail=""):
        print("  [%s] %s%s" % ("PASS" if condition else "FAIL", label,
                               ("  → " + detail) if detail else ""))
        if not condition:
            failures.append(label)

    cfg = {
        "seal": {
            "llm_mode": "local", "llm_model": "stub",
            "llm_base_url": "http://127.0.0.1:%d/v1" % port,
            "llm_timeout_sec": 10,
            # 显式指定 key 环境变量名，并保证它有值 ——
            # 否则调用方环境里残留的 ANTHROPIC_* 变量会让行为不可预期。
            "llm_api_key_env": "ANCHOR_STUB_KEY",
        },
        "privacy": {"allow_upload": True, "blacklist": [], "redact_patterns": []},
    }
    os.environ["ANCHOR_STUB_KEY"] = "stub-key"
    privacy = PrivacyFilter(cfg)
    compressor = CardCompressor(cfg, privacy)

    print("\n[1] 合法输出被接受")
    MODE["response"] = "grounded"
    card = compressor.compress(PACK)
    check("方法标记为 llm", str(card.get("method", "")).startswith("llm"),
          card.get("method", ""))
    check("三段齐全", all(k in card["body_md"] for k in ("卡点", "已尝试", "恢复第一步")))
    check("保真度高于阈值", card.get("fidelity", 0) >= 0.5,
          "fidelity=%.2f" % card.get("fidelity", 0))

    print("\n[2] 幻觉输出被拦截")
    MODE["response"] = "hallucinated"
    card = compressor.compress(PACK)
    check("已降级为模板卡", card.get("method") == "template", card.get("method", ""))
    check("模板卡不含幻觉文件",
          "quantum_kernel" not in card["body_md"])
    check("模板卡仍指向真实文件", "trl.py" in card["body_md"])

    print("\n[3] 无法解析的输出被丢弃")
    MODE["response"] = "garbage"
    card = compressor.compress(PACK)
    check("已降级为模板卡", card.get("method") == "template", card.get("method", ""))

    print("\n[4] 出网闸门")
    cfg2 = dict(cfg)
    cfg2["privacy"] = {"allow_upload": False, "blacklist": [], "redact_patterns": []}
    # 用**非回环**地址，否则本地端点豁免规则会让闸门永远不触发。
    # 192.0.2.x 是 RFC 5737 保留的文档用网段，不会真的发出去。
    cfg2["seal"] = dict(cfg["seal"])
    cfg2["seal"]["llm_base_url"] = "http://192.0.2.1:9/v1"
    compressor2 = CardCompressor(cfg2, PrivacyFilter(cfg2))
    # P2 修复：未授权出网**不能**抛 PermissionError 上来 ——
    # 抛出去会让整张卡片消失，A1/A2 臂没有提示可发，实验直接崩。
    # 正确行为是降级为纯规则模板卡，并记录 upload_not_allowed。
    card2 = compressor2.compress(PACK)
    check("未授权出网时不抛异常", card2 is not None)
    check("未授权出网时降级为模板卡", card2.get("method") == "template",
          card2.get("method", ""))
    check("降级原因已记录", "upload_not_allowed" in (card2.get("issues") or []),
          str(card2.get("issues")))
    check("降级卡仍可交付", bool(card2.get("body_md")))

    print("\n[5] 本地回环豁免（内容不出网，不该被拦）")
    cfg3 = dict(cfg)
    cfg3["privacy"] = {"allow_upload": False, "blacklist": [], "redact_patterns": []}
    cfg3["seal"] = dict(cfg["seal"])
    cfg3["seal"]["llm_base_url"] = "http://127.0.0.1:%d/v1" % port
    compressor3 = CardCompressor(cfg3, PrivacyFilter(cfg3))
    MODE["response"] = "grounded"   # 复位：否则沿用 [3] 的 garbage 降级
    card3 = compressor3.compress(PACK)
    check("本地端点未被隐私闸门误拦",
          str(card3.get("method", "")).startswith("llm"),
          card3.get("method", ""))

    server.shutdown()
    print()
    if failures:
        print("失败 %d 项: %s" % (len(failures), ", ".join(failures)))
        return 1
    print("LLM 压缩路径全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
