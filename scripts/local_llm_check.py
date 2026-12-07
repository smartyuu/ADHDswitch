"""验证 local 模式（OpenAI 兼容端点）的完整接线。

目的：在还没装 Ollama / LM Studio 之前，先确认
    seal.llm_mode = local
    + seal.llm_base_url = http://127.0.0.1:<port>/v1
这条路能完整跑通（配置驱动，不改代码）。

用一个临时的假 OpenAI 兼容端点做验证。
"""

from __future__ import print_function

import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

HR = "─" * 68

FAKE_CARD = {
    "current_point": "在 metrics/trl.py 上调整 TRL 计算逻辑",
    "tried": ["用 SQLite WAL 模式", "改过索引顺序"],
    "next_step": "打开 metrics/trl.py 第 42 行",
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            payload = {}
        prompt = ""
        for msg in payload.get("messages", []):
            if msg.get("role") == "user":
                prompt = msg.get("content", "")
        # 必须包含上下文包里真实存在的文件名，否则会被溯源校验拦下
        body = json.dumps(FAKE_CARD, ensure_ascii=False)
        data = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": body}}],
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main():
    print(HR)
    print("验证 local 模式接线（OpenAI 兼容端点）")
    print(HR)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base_url = "http://127.0.0.1:%d/v1" % port
    print("假本地端点: %s\n" % base_url)

    tmpdir = tempfile.mkdtemp(prefix="anchor_local_")
    try:
        run(base_url, tmpdir)
    finally:
        server.shutdown()
        shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


def run(base_url, tmpdir):
    from anchor.config import get_config
    from anchor.pipeline.compress import CardCompressor
    from anchor.pipeline.seal import ContextBuilder
    from anchor.storage.db import Database

    cfg = get_config()
    cfg.set_path("seal.llm_mode", "local")
    cfg.set_path("seal.llm_base_url", base_url)
    cfg.set_path("seal.llm_model", "qwen2.5:7b")
    # 显式指定 key 环境变量名并给值 —— 不依赖调用方环境里
    # 残留的 ANCHOR_LLM_API_KEY / ANTHROPIC_* ，否则行为不可预期。
    cfg.set_path("seal.llm_api_key_env", "ANCHOR_LOCAL_STUB_KEY")
    os.environ["ANCHOR_LOCAL_STUB_KEY"] = "stub-key"
    cfg.set_path("privacy.allow_upload", True)

    db = Database(os.path.join(tmpdir, "l.db"))
    base = time.time() - 600

    # 造一段真实上下文
    db.insert_event({
        "ts": base, "kind": "focus_change", "app": "code",
        "window_title": "trl.py - adhdswitch - Cursor",
        "url": None, "path": None, "repo": None, "payload": {},
        "workspace_key": "repo:adhdswitch", "sensitivity": 0,
    })
    db.insert_event({
        "ts": base + 10, "kind": "file_change", "app": "file",
        "window_title": None, "url": None,
        "path": "E:/work/adhdswitch/metrics/trl.py",
        "repo": "E:/work/adhdswitch", "payload": {},
        "workspace_key": "repo:adhdswitch", "sensitivity": 0,
    })

    builder = ContextBuilder(db, cfg)
    episode = {"workspace_key": "repo:adhdswitch", "started_at": base - 300,
               "ended_at": base + 60, "anchor_app": "code",
               "exit_reason": "switch", "productive": 1}
    pack = builder.build(episode)
    print("【1】上下文包")
    print("  files: %d  editor.path: %s"
          % (len(pack.get("files") or []),
             (pack.get("editor") or {}).get("path")))

    compressor = CardCompressor(cfg)
    card = compressor.compress(pack)

    print("\n【2】local 模式出卡")
    print("  method        : %s" % card.get("method"))
    print("  degraded      : %s" % card.get("degraded"))
    print("  degrade_reason: %s" % (card.get("degrade_reason") or "-"))
    print("  fidelity      : %s" % card.get("fidelity"))
    print("  latency_ms    : %s" % card.get("latency_ms"))
    print("  prompt_version: %s" % card.get("prompt_version"))
    print("  raw_output    : %s" % (card.get("raw_output") or "")[:70])

    print("\n【3】卡片正文")
    for line in (card.get("body_md") or "").splitlines():
        print("  " + line)

    ok = (card.get("method") or "").startswith("llm:")
    print("\n【4】结论")
    print("  local 模式接线: %s" % ("✓ 通（LLM 路径生效，未降级）" if ok
                                    else "✗ 仍在降级路径：%s"
                                    % card.get("degrade_reason")))
    print("  ⇒ 装好 Ollama / LM Studio 后，只需改配置：")
    print("      seal.llm_mode: local")
    print("      seal.llm_base_url: http://localhost:11434/v1")
    print("      seal.llm_model: qwen2.5:7b")
    print("    不需要改任何代码。")


if __name__ == "__main__":
    sys.exit(main())
